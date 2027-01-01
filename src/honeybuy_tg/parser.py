from dataclasses import dataclass
from enum import StrEnum
import re
from typing import Any


class ParsedAction(StrEnum):
    ADD_ITEMS = "add_items"
    REMOVE_ITEMS = "remove_items"
    MARK_BOUGHT = "mark_bought"
    SHOW_LIST = "show_list"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ParsedCommand:
    action: ParsedAction
    items: tuple[str, ...] = ()
    needs_confirmation: bool = False
    clarification_question: str | None = None
    ambiguous: bool = False
    repeated: bool = False


ADD_PREFIXES = (
    "не забудь купить",
    "надо купить",
    "нужно купить",
    "купи",
    "купить",
    "добавь",
    "добавить",
    "add",
    "buy",
)

REMOVE_PREFIXES = (
    "удали",
    "удалить",
    "убери",
    "убрать",
    "remove",
    "delete",
)

BOUGHT_PREFIXES = (
    "я купил",
    "я купила",
    "я купили",
    "мы купили",
    "купил",
    "купила",
    "купили",
    "куплено",
    "bought",
)

BOUGHT_SUFFIXES = (
    "куплено",
    "куплены",
    "куплен",
    "куплена",
    "купил",
    "купила",
    "купили",
    "bought",
)

VERB_ACTIONS = {
    **dict.fromkeys(ADD_PREFIXES, ParsedAction.ADD_ITEMS),
    **dict.fromkeys(REMOVE_PREFIXES, ParsedAction.REMOVE_ITEMS),
    **dict.fromkeys(BOUGHT_PREFIXES + BOUGHT_SUFFIXES, ParsedAction.MARK_BOUGHT),
}
COMMAND_VERB = re.compile(
    r"(?<![^\s,;:.!?])("
    + "|".join(sorted(VERB_ACTIONS, key=len, reverse=True))
    + r")(?=$|[\s,;:.!?])"
)
SPECULATION_OR_CHOICE = re.compile(r"\b(?:может быть|maybe|или|or)\b")
NEGATION = re.compile(r"\b(?:не|not|don['’]t(?! forget\b))\b")
CHAIN_CONNECTOR = re.compile(
    r"\b(?:и|and|[иа] еще|and don['’]t forget)$|, а$|^(?:и|and|а)\b"
)

BARE_LIST_WORDS = {"список", "list"}
SHOW_LIST_PHRASES = {
    *BARE_LIST_WORDS,
    "покажи список",
    "что купить",
    "что надо купить",
    "show list",
}

UNDO_PHRASE = re.compile(
    r"(?<![^\s,;:.!?])(?:"
    r"отмени|отмена|undo(?: last)?|(?:это )?не (?:надо|нужно)"
    r"|(?:последнее|предыдущее) убери"
    r"|(?:отмени|удали|убери) (?:последнее|предыдущее|предыдущие|добавленное"
    r"|(?:(?:то,? )?что|которое) (?:было добавлено|добавили?)"
    r"(?: в предыдущем сообщении)?)"
    r")(?=$|[\s,;:.!?])"
)
LIST_PHRASE = re.compile(
    r"(?<![^\s,;:.!?])(?:"
    + "|".join(sorted(SHOW_LIST_PHRASES - BARE_LIST_WORDS))
    + r")(?=$|[\s,;:.!?])"
)

FILLER_ITEMS = {
    "пожалуйста",
    "плиз",
    "please",
    "что еще",
    "что еще?",
}


def is_undo_added_request(text: str) -> bool:
    return UNDO_PHRASE.fullmatch(normalize_text(text)) is not None


def parse_shopping_text(
    text: str, *, default_action: ParsedAction | None = None
) -> ParsedCommand:
    normalized = normalize_text(text)
    normalized = strip_leading_filler(normalized)
    if not normalized:
        return unknown_command()

    if normalized in SHOW_LIST_PHRASES:
        return ParsedCommand(action=ParsedAction.SHOW_LIST)

    chain = parse_command_chain(normalized)
    if chain is not None:
        return chain

    add_items = strip_prefix(normalized, ADD_PREFIXES)
    if add_items is not None:
        return items_command(ParsedAction.ADD_ITEMS, add_items)

    remove_items = strip_prefix(normalized, REMOVE_PREFIXES)
    if remove_items is not None:
        return items_command(ParsedAction.REMOVE_ITEMS, remove_items)

    bought_items = strip_prefix(normalized, BOUGHT_PREFIXES)
    if bought_items is not None:
        return items_command(ParsedAction.MARK_BOUGHT, bought_items)

    bought_suffix = strip_suffix(normalized, BOUGHT_SUFFIXES)
    if bought_suffix is not None:
        return items_command(ParsedAction.MARK_BOUGHT, bought_suffix)

    if default_action is not None and not COMMAND_VERB.search(normalized):
        return items_command(default_action, normalized)

    return unknown_command()


def ambiguous_command(*, needs_confirmation: bool = True) -> ParsedCommand:
    return ParsedCommand(
        action=ParsedAction.UNKNOWN,
        needs_confirmation=needs_confirmation,
        clarification_question="Please send one clear shopping action at a time.",
        ambiguous=True,
    )


def parse_command_chain(text: str) -> ParsedCommand | None:
    """Recognize repeated or conflicting instructions in normalized text."""
    if UNDO_PHRASE.search(text):
        # Only a complete undo request may reach reply-context handling.
        return None if UNDO_PHRASE.fullmatch(text) else ambiguous_command()

    # Exclude the verb in a list request such as "что купить" itself.
    remainder, lists = LIST_PHRASE.subn(" ", text)
    if lists > 1 or (lists and COMMAND_VERB.search(remainder)):
        return ambiguous_command()

    clauses = COMMAND_VERB.split(text)
    verbs = clauses[1::2]
    if SPECULATION_OR_CHOICE.search(text):
        # Without an explicit action this may just be conversation in a group.
        return ambiguous_command(needs_confirmation=bool(verbs))
    if not verbs:
        return None

    # "list" can be a noun ("remove milk from the list") or its own clause.
    if any(
        part.strip() in BARE_LIST_WORDS
        for part in re.split(r"[,;:.!?]|\b(?:и|and|а)\b", text)
    ):
        return ambiguous_command()

    action = VERB_ACTIONS[verbs[0]]
    fragments = clauses[::2]
    if any(NEGATION.search(part) for part in fragments) or any(
        VERB_ACTIONS[v] != action for v in verbs
    ):
        return ambiguous_command()
    if len(verbs) == 1:
        return None

    # Only parse chains starting with an explicit command or a bought suffix.
    if clauses[0] and verbs[0] not in BOUGHT_SUFFIXES:
        return None

    parts = []
    for part in fragments:
        part = part.strip(" ,;:.!?")
        part = CHAIN_CONNECTOR.sub("", part)
        parts.append(strip_leading_filler(part.strip(" ,;:.!?")))
    items = split_items(",".join(parts))
    if not items:
        return ambiguous_command()
    return ParsedCommand(action=action, items=tuple(items), repeated=True)


def normalize_text(text: str) -> str:
    text = text.casefold().strip()
    text = text.replace("ё", "е")
    text = re.sub(r"[.!?]+$", "", text)
    return " ".join(text.split())


def strip_leading_filler(text: str) -> str:
    return re.sub(r"^(пожалуйста|плиз|please)[,\s]+", "", text).strip()


def parsed_command_from_ai(payload: dict[str, Any]) -> ParsedCommand:
    try:
        action = ParsedAction(str(payload.get("action", "unknown")))
    except ValueError:
        action = ParsedAction.UNKNOWN

    raw_items = payload.get("items", [])
    items = tuple(
        item.strip() for item in raw_items if isinstance(item, str) and item.strip()
    )
    clarification = payload.get("clarification_question")
    return ParsedCommand(
        action=action,
        items=items,
        needs_confirmation=bool(payload.get("needs_confirmation", False)),
        clarification_question=clarification
        if isinstance(clarification, str)
        else None,
    )


def strip_prefix(text: str, prefixes: tuple[str, ...]) -> str | None:
    for prefix in sorted(prefixes, key=len, reverse=True):
        if text == prefix:
            return ""
        if text.startswith(prefix + " "):
            return text[len(prefix) :].strip(" ,;:")
    return None


def strip_suffix(text: str, suffixes: tuple[str, ...]) -> str | None:
    for suffix in sorted(suffixes, key=len, reverse=True):
        if text.endswith(" " + suffix):
            return text[: -len(suffix)].strip(" ,;:")
    return None


def items_command(action: ParsedAction, raw_items: str) -> ParsedCommand:
    items = split_items(raw_items)
    if not items:
        return ParsedCommand(
            action=ParsedAction.UNKNOWN,
            needs_confirmation=True,
            clarification_question="What item?",
        )
    return ParsedCommand(action=action, items=tuple(items))


def split_items(raw_items: str) -> list[str]:
    raw_items = raw_items.strip(" ,;:")
    if not raw_items:
        return []

    raw_items = re.sub(r"\s+(и|and)\s+", ",", raw_items)
    raw_items = re.sub(r"^(пожалуйста|плиз|please)[,\s]+", "", raw_items)
    return [
        item
        for item in (" ".join(part.strip().split()) for part in raw_items.split(","))
        if item and item not in FILLER_ITEMS
    ]


def unknown_command() -> ParsedCommand:
    return ParsedCommand(
        action=ParsedAction.UNKNOWN,
        needs_confirmation=True,
        clarification_question=(
            "I could not understand that.\n\n"
            "Try: купи молоко, молоко купил, or удали молоко"
        ),
    )
