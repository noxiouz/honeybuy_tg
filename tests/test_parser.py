import pytest

from honeybuy_tg.parser import ParsedAction, parse_shopping_text


def test_parse_add_items_from_russian_voice_transcript():
    parsed = parse_shopping_text("Купи молоко и хлеб")

    assert parsed.action == ParsedAction.ADD_ITEMS
    assert parsed.items == ("молоко", "хлеб")


def test_parse_remove_item_from_russian_voice_transcript():
    parsed = parse_shopping_text("удали молоко")

    assert parsed.action == ParsedAction.REMOVE_ITEMS
    assert parsed.items == ("молоко",)


def test_parse_bought_item_from_russian_voice_transcript():
    parsed = parse_shopping_text("молоко куплено")

    assert parsed.action == ParsedAction.MARK_BOUGHT
    assert parsed.items == ("молоко",)


def test_parse_bought_item_from_suffix_phrase():
    parsed = parse_shopping_text("яйца купил")

    assert parsed.action == ParsedAction.MARK_BOUGHT
    assert parsed.items == ("яйца",)


def test_parse_bought_item_from_prefix_phrase():
    parsed = parse_shopping_text("купил хлеб")

    assert parsed.action == ParsedAction.MARK_BOUGHT
    assert parsed.items == ("хлеб",)


def test_parse_show_list():
    parsed = parse_shopping_text("покажи список")

    assert parsed.action == ParsedAction.SHOW_LIST
    assert parsed.items == ()


def test_unknown_command_needs_confirmation():
    parsed = parse_shopping_text("что-то непонятное")

    assert parsed.action == ParsedAction.UNKNOWN
    assert parsed.needs_confirmation


def test_bare_voice_item_list_can_default_to_add():
    parsed = parse_shopping_text(
        "Яйца и масло.",
        default_action=ParsedAction.ADD_ITEMS,
    )

    assert parsed.action == ParsedAction.ADD_ITEMS
    assert parsed.items == ("яйца", "масло")


def test_local_parser_filters_filler_items():
    parsed = parse_shopping_text(
        "пожалуйста, купи воды, водки, немного помидоров, десяток яиц, хлеба, "
        "что еще?, мусорные пакеты"
    )

    assert parsed.action == ParsedAction.ADD_ITEMS
    assert parsed.items == (
        "воды",
        "водки",
        "немного помидоров",
        "десяток яиц",
        "хлеба",
        "мусорные пакеты",
    )


@pytest.mark.parametrize(
    ("text", "action", "items"),
    [
        ("купи молоко и купи хлеб", ParsedAction.ADD_ITEMS, ("молоко", "хлеб")),
        ("купить молоко, купить хлеб", ParsedAction.ADD_ITEMS, ("молоко", "хлеб")),
        ("Купить молоко. Купить хлеб", ParsedAction.ADD_ITEMS, ("молоко", "хлеб")),
        ("купить молоко купить хлеб", ParsedAction.ADD_ITEMS, ("молоко", "хлеб")),
        ("купить молоко и ещё купить хлеб", ParsedAction.ADD_ITEMS, ("молоко", "хлеб")),
        ("Купи молоко. А ещё купи хлеб", ParsedAction.ADD_ITEMS, ("молоко", "хлеб")),
        (
            "купи сыр и не забудь купить молоко",
            ParsedAction.ADD_ITEMS,
            ("сыр", "молоко"),
        ),
        ("купить купить хлеб", ParsedAction.ADD_ITEMS, ("хлеб",)),
        ("добавь сыр и купи рис", ParsedAction.ADD_ITEMS, ("сыр", "рис")),
        ("удали соль, убери сахар", ParsedAction.REMOVE_ITEMS, ("соль", "сахар")),
        (
            "купил сыр, купила рис и купили чай",
            ParsedAction.MARK_BOUGHT,
            ("сыр", "рис", "чай"),
        ),
        ("молоко купил и хлеб купила", ParsedAction.MARK_BOUGHT, ("молоко", "хлеб")),
        ("buy milk and add bread", ParsedAction.ADD_ITEMS, ("milk", "bread")),
        ("bought milk, bought tea", ParsedAction.MARK_BOUGHT, ("milk", "tea")),
        (
            "buy additives and buy butter",
            ParsedAction.ADD_ITEMS,
            ("additives", "butter"),
        ),
    ],
)
def test_same_action_chain_keeps_only_items_in_order(text, action, items):
    parsed = parse_shopping_text(text)

    assert parsed.action == action
    assert parsed.items == items


@pytest.mark.parametrize("default", [None, ParsedAction.ADD_ITEMS])
@pytest.mark.parametrize(
    "text",
    [
        "купил молоко, купить хлеб",
        "Купи хлеб, а молоко купил",
        "купи молоко, хлеб не надо",
        "buy milk and remove bread",
        "купи молоко или купи хлеб",
        "может быть, молоко куплено",
        "купи молоко и, может быть, хлеб",
        "молоко или хлеб",
        "хлеб не надо",
        "хлеб не нужно",
        "купить сыр и отмени",
        "отмени и купить сыр",
        "купи сыр, покажи список",
        "покажи список, купи сыр",
        "отмени и покажи список",
        "покажи список и отмени",
        "купи сыр и что купить",
        "что купить, купи сыр",
    ],
)
def test_ambiguous_actions_require_specific_clarification_even_for_voice_retry(
    text, default
):
    parsed = parse_shopping_text(text, default_action=default)

    assert parsed.ambiguous
    assert not parsed.items
    assert parsed.clarification_question
    assert (
        parsed.clarification_question
        != parse_shopping_text("привет").clarification_question
    )


def test_do_not_forget_to_buy_is_a_positive_request():
    parsed = parse_shopping_text("не забудь купить кофе")

    assert parsed.action == ParsedAction.ADD_ITEMS
    assert parsed.items == ("кофе",)


@pytest.mark.parametrize("text", ["удали, пожалуйста, хлеб", "удали: хлеб"])
def test_punctuation_after_remove_preserves_named_target(text):
    parsed = parse_shopping_text(text)

    assert parsed.action == ParsedAction.REMOVE_ITEMS
    assert parsed.items == ("хлеб",)
