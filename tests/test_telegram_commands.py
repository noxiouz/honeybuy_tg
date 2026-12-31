from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import SendMessage
from aiogram.types import Voice

from honeybuy_tg.parser import parse_shopping_text
from tests.test_telegram_bot import (
    build_inline_test_context,
    make_text_update,
)

pytestmark = pytest.mark.asyncio


async def send_command(dispatcher, bot, text, *, voice, ai_action, question=None):
    update = make_text_update(text, message_id=20, update_id=2)
    if voice:
        note = Voice(file_id="voice", file_unique_id="unique", duration=1)
        message = update.message.model_copy(update={"text": None, "voice": note})
        update = update.model_copy(update={"message": message})
    parser = None
    if ai_action:
        parser = AsyncMock()
        parser.parse.return_value = {
            "action": ai_action,
            "items": ["молоко"],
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
    ],
)
async def test_noncommands_do_not_mutate_or_offer_bare_items(
    tmp_path, voice, text, ai_action
):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    milk = await storage.add_item(chat_id=1, name="молоко", created_by=42)

    await send_command(dispatcher, bot, text, voice=voice, ai_action=ai_action)

    assert await storage.list_items(chat_id=1) == [milk]
    assert all(
        request.reply_markup is None
        for request in session.requests
        if isinstance(request, SendMessage)
    )
