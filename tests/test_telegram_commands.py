from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import SendMessage
from aiogram.types import Voice

from honeybuy_tg.models import ItemStatus
from honeybuy_tg.parser import ParsedAction, ambiguous_command, parse_shopping_text
from honeybuy_tg.telegram_bot import parse_text_command_with_ai_fallback
from tests.test_telegram_bot import (
    build_inline_test_context,
    make_text_update,
    sent_message_texts,
)

pytestmark = pytest.mark.asyncio


async def send_command(
    dispatcher,
    bot,
    text,
    *,
    voice,
    ai_action,
    question=None,
    reply_id=None,
    ai_item=None,
):
    update = make_text_update(
        text,
        message_id=reply_id + 1 if reply_id else 20,
        reply_text="Added молоко" if reply_id else None,
        update_id=2,
    )
    if voice:
        note = Voice(file_id="voice", file_unique_id="unique", duration=1)
        message = update.message.model_copy(update={"text": None, "voice": note})
        update = update.model_copy(update={"message": message})
    parser = None
    if ai_action:
        parser = AsyncMock()
        if ai_item is None:
            ai_item = "__last_added__" if ai_action == "remove_items" else "молоко"
        parser.parse.return_value = {
            "action": ai_action,
            "items": [ai_item],
            "needs_confirmation": question is not None,
            "clarification_question": question,
        }
    dispatcher["honeybuy"] = replace(
        dispatcher["honeybuy"],
        text_parser=parser,
        transcriber=AsyncMock(transcribe=AsyncMock(return_value=text)),
        convert_voice_to_webm=AsyncMock(),
    )
    await dispatcher.feed_update(bot, update)


async def tracked_add(tmp_path):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    await dispatcher.feed_update(bot, make_text_update("/add молоко"))
    before = await storage.list_items(chat_id=1)
    assert [item.name for item in before] == ["молоко"]
    added_id = session.next_message_id
    assert await storage.get_bot_message(chat_id=1, message_id=added_id)
    session.requests.clear()
    return storage, dispatcher, session, bot, before, added_id


@pytest.mark.parametrize("voice", [False, True])
@pytest.mark.parametrize("ai_action", [None, "add_items"])
@pytest.mark.parametrize(
    "text",
    [
        "купил молоко, купить хлеб",
        "Купи хлеб, а молоко купил",
        "купи молоко, хлеб не надо",
    ],
)
async def test_mixed_commands_clarify_without_mutation_or_buttons(
    tmp_path, voice, ai_action, text
):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    await dispatcher.feed_update(bot, make_text_update("/add молоко"))
    before = await storage.list_items(chat_id=1)
    assert [item.name for item in before] == ["молоко"]
    session.requests.clear()

    await send_command(dispatcher, bot, text, voice=voice, ai_action=ai_action)

    assert await storage.list_items(chat_id=1) == before
    replies = [
        request for request in session.requests if isinstance(request, SendMessage)
    ]
    assert len(replies) == 1
    assert replies[0].reply_markup is None
    prompt = parse_shopping_text(text).clarification_question
    assert prompt and prompt in replies[0].text


@pytest.mark.parametrize("voice", [False, True])
@pytest.mark.parametrize("ai_action", ["add_items", "mark_bought"])
async def test_repeated_add_keeps_both_items_despite_wrong_ai(
    tmp_path, voice, ai_action
):
    storage, dispatcher, _, bot = await build_inline_test_context(tmp_path)

    await send_command(
        dispatcher, bot, "купи молоко и купи хлеб", voice=voice, ai_action=ai_action
    )

    assert [item.name for item in await storage.list_items(chat_id=1)] == [
        "молоко",
        "хлеб",
    ]


@pytest.mark.parametrize("voice", [False, True])
@pytest.mark.parametrize(
    "text, ai_action, question",
    [
        ("купить молоко", "mark_bought", None),
        ("купил молоко", "add_items", None),
        ("купи молоко и купи хлеб", "add_items", "Which milk?"),
    ],
)
async def test_action_conflict_or_confirmation_requires_plain_clarification(
    tmp_path, voice, text, ai_action, question
):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    milk = await storage.add_item(chat_id=1, name="молоко", created_by=42)

    await send_command(
        dispatcher, bot, text, voice=voice, ai_action=ai_action, question=question
    )

    assert await storage.list_items(chat_id=1) == [milk]
    (answer,) = [
        request for request in session.requests if isinstance(request, SendMessage)
    ]
    assert answer.reply_markup is None
    assert answer.text.strip()
    if question:
        assert question in answer.text


@pytest.mark.parametrize("voice", [False, True])
@pytest.mark.parametrize(
    "text, ai_action",
    [
        ("я не купил молоко", "mark_bought"),
        ("может быть купить молоко", "add_items"),
        ("может быть купить молоко", None),
        ("может быть, молоко куплено", "mark_bought"),
        ("купи молоко и, может быть, хлеб", None),
        ("купи молоко и, может быть, хлеб", "add_items"),
        ("молоко или хлеб", "add_items"),
        ("молоко или хлеб", None),
    ],
)
async def test_noncommands_do_not_mutate_or_offer_bare_items(
    tmp_path, voice, text, ai_action
):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    milk = await storage.add_item(chat_id=1, name="молоко", created_by=42)

    await send_command(dispatcher, bot, text, voice=voice, ai_action=ai_action)

    assert await storage.list_items(chat_id=1) == [milk]
    replies = [
        request for request in session.requests if isinstance(request, SendMessage)
    ]
    assert all(request.reply_markup is None for request in replies)
    if text == "молоко или хлеб" and not voice and ai_action is None:
        assert not replies


@pytest.mark.parametrize(
    "text, voice, ai_action, reply",
    [
        ("хлеб не надо", False, None, False),
        ("хлеб не нужно", True, None, False),
        ("хлеб не надо", True, "remove_items", True),
        ("хлеб не нужно", False, "remove_items", False),
        ("купить сыр и отмени", False, None, False),
        ("отмени и купи сыр", True, "remove_items", False),
        ("купи сыр, покажи список", True, None, False),
        ("отмени и покажи список", False, "remove_items", True),
        ("что купить, купи сыр", False, None, False),
    ],
)
async def test_ambiguous_undo_or_list_cannot_apply_previous_add(
    tmp_path, text, voice, ai_action, reply
):
    storage, dispatcher, session, bot, before, added_id = await tracked_add(tmp_path)

    await send_command(
        dispatcher,
        bot,
        text,
        voice=voice,
        ai_action=ai_action,
        reply_id=added_id if reply else None,
    )

    assert await storage.list_items(chat_id=1) == before
    (answer,) = [
        request for request in session.requests if isinstance(request, SendMessage)
    ]
    assert answer.parse_mode is None
    assert answer.reply_markup is None
    prompt = parse_shopping_text(text).clarification_question
    assert prompt and prompt in answer.text
    with storage.connect() as db:
        assert not db.execute("SELECT 1 FROM pending_confirmations").fetchone()
        assert not db.execute(
            "SELECT 1 FROM events WHERE raw_text = ? AND status = 'ok'", (text,)
        ).fetchone()


@pytest.mark.parametrize("text", ["не надо", "это не надо", "отмени"])
async def test_explicit_undo_still_applies_latest_add(tmp_path, text):
    storage, dispatcher, _, bot = await build_inline_test_context(tmp_path)
    await dispatcher.feed_update(bot, make_text_update("/add молоко"))
    assert await storage.list_items(chat_id=1)

    await send_command(dispatcher, bot, text, voice=False, ai_action=None)

    assert await storage.list_items(chat_id=1) == []


async def test_remove_from_the_list_is_not_a_second_command():
    parser = AsyncMock()
    parser.parse.return_value = {
        "action": "remove_items",
        "items": ["milk"],
        "needs_confirmation": False,
        "clarification_question": None,
    }

    parsed = await parse_text_command_with_ai_fallback(
        "remove milk from the list", text_parser=parser
    )

    assert parsed.action == ParsedAction.REMOVE_ITEMS
    assert parsed.items == ("milk",)


@pytest.mark.parametrize(
    "text, ai_action, ai_item, voice, reply",
    [
        ("удали хлеб", "remove_items", "__last_added__", False, False),
        ("удали хлеб", "remove_items", "__last_added__", True, False),
        ("удали, пожалуйста, хлеб", "remove_items", "__last_added__", False, False),
        ("удали, пожалуйста, хлеб", "remove_items", "__last_added__", True, False),
        ("хлеб куплен", "mark_bought", "это", True, True),
        ("удали хлеб", "remove_items", "это", False, True),
        ("удали это", "remove_items", "молоко", False, True),
    ],
)
async def test_ai_cannot_swap_named_products_and_context_references(
    tmp_path, text, ai_action, ai_item, voice, reply
):
    storage, dispatcher, session, bot, before, added_id = await tracked_add(tmp_path)

    await send_command(
        dispatcher,
        bot,
        text,
        voice=voice,
        ai_action=ai_action,
        ai_item=ai_item,
        reply_id=added_id if reply else None,
    )

    assert await storage.list_items(chat_id=1) == before
    (answer,) = [
        request for request in session.requests if isinstance(request, SendMessage)
    ]
    assert answer.parse_mode is None
    assert answer.reply_markup is None
    assert ambiguous_command().clarification_question in answer.text


@pytest.mark.parametrize("voice", [False, True])
@pytest.mark.parametrize(
    "text, action",
    [
        ("удали молоко и чай", "remove_items"),
        ("купил молоко и чай", "mark_bought"),
    ],
)
async def test_partial_ai_parse_cannot_skip_unresolved_item(
    tmp_path, voice, text, action
):
    storage, dispatcher, session, bot, before, _ = await tracked_add(tmp_path)

    await send_command(
        dispatcher, bot, text, voice=voice, ai_action=action, ai_item="молоко"
    )

    assert await storage.list_items(chat_id=1) == before
    reply = " ".join(sent_message_texts(session)).casefold()
    assert reply and "marked bought" not in reply and "removed" not in reply
    with storage.connect() as db:
        assert not db.execute(
            "SELECT 1 FROM events WHERE raw_text = ? AND status = 'ok'", (text,)
        ).fetchone()


async def test_partial_ai_parse_preserves_both_resolved_names(tmp_path):
    storage, dispatcher, _, bot, *_ = await tracked_add(tmp_path)
    await storage.add_item(chat_id=1, name="чай", created_by=42)

    await send_command(
        dispatcher, bot, "купил молоко и чай", voice=False, ai_action="mark_bought"
    )

    bought = await storage.list_items(chat_id=1, status=ItemStatus.BOUGHT)
    assert {item.name for item in bought} == {"молоко", "чай"}
