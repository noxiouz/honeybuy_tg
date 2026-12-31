from unittest.mock import AsyncMock

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import Update, Voice
import pytest

from tests import test_telegram_bot as tg

pytestmark = pytest.mark.asyncio


def fail_requests(monkeypatch, session, method_type, error, message, times=1):
    original = session.make_request

    async def request(bot, method, timeout=None):
        nonlocal times
        if isinstance(method, method_type) and times:
            times -= 1
            session.requests.append(method)
            if error is TelegramRetryAfter:
                raise error(method=method, message=message, retry_after=0)
            raise error(method=method, message=message)
        return await original(bot, method, timeout)

    monkeypatch.setattr(session, "make_request", request)


def callback(data, message_id):
    message = tg.make_text_update("Confirm", message_id=message_id).message
    return Update.model_validate(
        {
            "update_id": 2,
            "callback_query": {
                "id": "tap",
                "from": message.from_user,
                "chat_instance": "instance",
                "message": message,
                "data": data,
            },
        }
    )


# D1. Delivery failures after applying a change.


@pytest.mark.parametrize(
    ("error", "times"),
    [
        (TelegramRetryAfter, 1),
        (TelegramRetryAfter, 10),
        (TelegramForbiddenError, 1),
        (TelegramNetworkError, 1),
    ],
)
async def test_add_retries_only_rate_limited_delivery(
    tmp_path, monkeypatch, error, times
):
    storage, dispatcher, session, bot = await tg.build_inline_test_context(tmp_path)
    fail_requests(monkeypatch, session, SendMessage, error, "send failed", times)
    add = AsyncMock(wraps=storage.add_item)
    monkeypatch.setattr(storage, "add_item", add)
    first_id = session.next_message_id

    await dispatcher.feed_update(bot, tg.make_text_update("/add milk"))

    add.assert_awaited_once()
    (item,) = await storage.list_items(chat_id=1)
    attempts = tg.sent_message_texts(session)
    assert len(set(attempts)) == 1 and "milk" in attempts[0]
    if error is TelegramRetryAfter and times == 1:
        assert len(attempts) == 2
        tracked = await storage.get_bot_message(chat_id=1, message_id=first_id + 1)
        assert tracked["item_ids"] == str(item.id)
    else:
        if error is TelegramRetryAfter:
            assert 1 < len(attempts) <= times
        else:
            assert len(attempts) == 1
        assert await storage.get_latest_bot_message(chat_id=1, kind="added") is None


@pytest.mark.parametrize(
    ("method", "error", "reason", "fallback"),
    [
        (
            EditMessageText,
            TelegramBadRequest,
            "Bad Request: message is not modified",
            False,
        ),
        (
            EditMessageText,
            TelegramBadRequest,
            "Bad Request: message can't be edited",
            True,
        ),
        (EditMessageText, TelegramForbiddenError, "Forbidden: bot blocked", False),
        (
            AnswerCallbackQuery,
            TelegramBadRequest,
            "Bad Request: query is too old",
            False,
        ),
    ],
)
async def test_voice_confirmation_delivery(
    tmp_path, monkeypatch, method, error, reason, fallback
):
    storage, dispatcher, session, bot = await tg.build_inline_test_context(tmp_path)
    pending = await storage.create_pending_confirmation(
        chat_id=1, user_id=42, source_message_id=9, items_json='["milk"]'
    )
    fail_requests(monkeypatch, session, method, error, reason)

    await dispatcher.feed_update(bot, callback(f"voice_confirm:add:{pending}", 10))

    (item,) = await storage.list_items(chat_id=1)
    assert item.name == "milk"
    (ack,) = tg.callback_answers(session)
    assert ack.callback_query_id == "tap"
    sends = [m for m in session.requests if isinstance(m, SendMessage)]
    if fallback:
        (sent,) = sends
        assert sent.chat_id == 1 and "milk" in sent.text
    else:
        assert not sends
    if error is not TelegramForbiddenError:
        tracked = await storage.get_bot_message(
            chat_id=1, message_id=session.next_message_id if fallback else 10
        )
        assert tracked["kind"] == "added"
        assert tracked["item_ids"] == str(item.id)


async def test_voice_send_timeout_does_not_report_processing_failure(
    tmp_path, monkeypatch
):
    tg.install_routing_fakes(
        monkeypatch,
        trace=[],
        shopping_response={
            "action": "add_items",
            "items": ["молоко"],
            "needs_confirmation": False,
            "clarification_question": None,
        },
    )
    monkeypatch.setattr(
        "honeybuy_tg.telegram_bot.VoiceTranscriber", tg.FakeVoiceTranscriber
    )
    monkeypatch.setattr("honeybuy_tg.telegram_bot.convert_voice_to_webm", AsyncMock())
    storage, dispatcher, session, bot = await tg.build_inline_test_context(
        tmp_path, openai_api_key="test"
    )
    fail_requests(monkeypatch, session, SendMessage, TelegramNetworkError, "timeout")
    voice = Voice(file_id="voice", file_unique_id="one", duration=1)
    message = tg.make_text_update("").message.model_copy(
        update={"text": None, "voice": voice}
    )
    await dispatcher.feed_update(bot, Update(update_id=1, message=message))

    assert [item.name for item in await storage.list_items(chat_id=1)] == ["молоко"]
    (result,) = tg.sent_message_texts(session)
    assert "молоко" in result


async def test_long_shop_item_callback_answer_is_bounded(tmp_path):
    storage, dispatcher, session, bot = await tg.build_inline_test_context(tmp_path)
    name = "large " + "x" * 210
    item = await storage.add_item(
        chat_id=1, created_by=42, name=name, canonical_key=name, canonical_name=name
    )
    await dispatcher.feed_update(bot, tg.make_text_update("/shop"))
    await dispatcher.feed_update(
        bot, callback(f"shop_bought:{item.id}", session.next_message_id)
    )

    (answer,) = tg.callback_answers(session)
    assert len(answer.text or "") <= 200
    assert await storage.list_items(chat_id=1) == []


@pytest.mark.parametrize("replace", [True, False])
async def test_shop_refresh_recovers_after_edit_failure(tmp_path, monkeypatch, replace):
    storage, dispatcher, session, bot = await tg.build_inline_test_context(tmp_path)
    milk = await storage.add_item(chat_id=1, created_by=42, name="milk")
    bread = await storage.add_item(chat_id=1, created_by=42, name="bread")
    await dispatcher.feed_update(bot, tg.make_text_update("/shop"))
    original_id = session.next_message_id
    session.requests.clear()
    if replace:
        fail_requests(
            monkeypatch,
            session,
            EditMessageText,
            TelegramBadRequest,
            "Bad Request: message can't be edited",
        )
    else:
        fail_requests(
            monkeypatch, session, EditMessageText, TelegramNetworkError, "timeout"
        )

    await dispatcher.feed_update(bot, callback(f"shop_bought:{milk.id}", original_id))

    assert len(tg.callback_answers(session)) == 1
    edits = [m for m in session.requests if isinstance(m, EditMessageText)]
    sends = [m for m in session.requests if isinstance(m, SendMessage)]
    if replace:
        assert len(edits) == 1
        (result,) = sends
        assert session.next_message_id != original_id
    else:
        assert not sends
        first, result = edits
        assert first.text == result.text
        assert first.message_id == result.message_id == original_id
    assert result.chat_id == 1 and "milk" in result.text and "bread" in result.text
    assert [
        b.callback_data for row in result.reply_markup.inline_keyboard for b in row
    ] == [f"shop_bought:{bread.id}"]
    tracked = await storage.get_bot_message(
        chat_id=1, message_id=session.next_message_id
    )
    assert tracked["kind"] == "shop"
    assert set(map(int, tracked["item_ids"].split(","))) == {milk.id, bread.id}
    rows = await storage.get_shop_session_items(
        chat_id=1, message_id=session.next_message_id
    )
    assert {r["item_id"]: r["checked"] for r in rows} == {milk.id: 1, bread.id: 0}
