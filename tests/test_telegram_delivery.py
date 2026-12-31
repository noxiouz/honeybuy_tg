from html import escape
from unittest.mock import AsyncMock

from aiogram.exceptions import (
    ClientDecodeError,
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
DECODE_SENTINEL = "private-response-content"


def fail_requests(monkeypatch, session, method_type, error, message, times=1):
    original = session.make_request

    async def request(bot, method, timeout=None):
        nonlocal times
        if isinstance(method, method_type) and times:
            times -= 1
            session.requests.append(method)
            if error is ClientDecodeError:
                raise ClientDecodeError(message, ValueError("invalid JSON"), DECODE_SENTINEL)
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


def assert_response_private(storage, caplog):
    with storage.connect() as db:
        events = [tuple(row) for row in db.execute("SELECT * FROM events")]
    assert DECODE_SENTINEL not in repr(events)
    assert DECODE_SENTINEL not in caplog.text


@pytest.mark.parametrize("method", [AnswerCallbackQuery, EditMessageText])
async def test_voice_confirmation_decode_failure(tmp_path, monkeypatch, caplog, method):
    storage, dispatcher, session, bot = await tg.build_inline_test_context(tmp_path)
    pending = await storage.create_pending_confirmation(
        chat_id=1, user_id=42, source_message_id=9, items_json='["milk"]'
    )
    fail_requests(monkeypatch, session, method, ClientDecodeError, "decode failed")

    await dispatcher.feed_update(bot, callback(f"voice_confirm:add:{pending}", 10))

    assert [item.name for item in await storage.list_items(chat_id=1)] == ["milk"]
    assert len(tg.callback_answers(session)) == 1
    (edit,) = [m for m in session.requests if isinstance(m, EditMessageText)]
    assert edit.message_id == 10 and "milk" in edit.text
    assert not tg.sent_message_texts(session)
    assert_response_private(storage, caplog)


@pytest.mark.parametrize("error", [TelegramNetworkError, ClientDecodeError])
async def test_voice_send_failure_does_not_report_processing_failure(
    tmp_path, monkeypatch, caplog, error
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
    fail_requests(monkeypatch, session, SendMessage, error, "send failed")
    voice = Voice(file_id="voice", file_unique_id="one", duration=1)
    message = tg.make_text_update("").message.model_copy(
        update={"text": None, "voice": voice}
    )
    await dispatcher.feed_update(bot, Update(update_id=1, message=message))

    assert [item.name for item in await storage.list_items(chat_id=1)] == ["молоко"]
    assert_response_private(storage, caplog)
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


# D2. Telegram text limits and per-page context.


@pytest.mark.parametrize("kind", ["list", "shop"])
async def test_long_list_pages_keep_item_context(tmp_path, kind):
    storage, dispatcher, session, bot = await tg.build_inline_test_context(tmp_path)
    items = {}
    for i in range(40):
        name = f"Product {i:02d} <A&B> " + "x" * 105
        item = await storage.add_item(
            chat_id=1, created_by=42, name=name, canonical_key=name, canonical_name=name
        )
        items[item.id] = escape(name) if kind == "list" else name
    first_id = session.next_message_id + 1

    await dispatcher.feed_update(bot, tg.make_text_update(f"/{kind}"))

    pages = [m for m in session.requests if isinstance(m, SendMessage)]
    assert len(pages) > 1
    shown = []
    for message_id, page in enumerate(pages, first_id):
        assert page.chat_id == 1 and 0 < len(page.text) <= 4096
        if kind == "list":
            assert page.parse_mode == "HTML" and "<A&B>" not in page.text
        ids = [key for key, name in items.items() if name in page.text]
        assert ids
        shown.extend(ids)
        tracked = await storage.get_bot_message(chat_id=1, message_id=message_id)
        assert tracked["kind"] == kind
        assert sorted(map(int, tracked["item_ids"].split(","))) == ids
        if kind == "shop":
            rows = await storage.get_shop_session_items(
                chat_id=1, message_id=message_id
            )
            assert sorted(row["item_id"] for row in rows) == ids
            buttons = [
                button for row in page.reply_markup.inline_keyboard for button in row
            ]
            assert sorted(button.callback_data for button in buttons) == sorted(
                f"shop_bought:{key}" for key in ids
            )
    assert sorted(shown) == sorted(items)


async def test_long_recipe_list_keeps_each_recipe(tmp_path):
    storage, dispatcher, session, bot = await tg.build_inline_test_context(tmp_path)
    names = [f"Recipe {i:02d} " + "a" * 90 for i in range(45)]
    for name in names:
        await storage.save_recipe(
            chat_id=1,
            created_by=42,
            name=name,
            source_url=None,
            ingredients=[("milk", None)],
        )
    await dispatcher.feed_update(bot, tg.make_text_update("/recipes"))

    pages = tg.sent_message_texts(session)
    assert len(pages) > 1
    assert all(0 < len(page) <= 4096 for page in pages)
    for name in names:
        assert sum(page.count(name) for page in pages) == 1


async def test_html_pages_keep_escaped_categories_together(tmp_path):
    storage, dispatcher, session, bot = await tg.build_inline_test_context(tmp_path)
    categories = ["🥦 <Veg & herbs>", "🍊 <Fruit>"]
    by_name = {}
    for i in range(50):
        name = f"Food {i:02d} " + "x" * 95
        by_name[name] = categories[i % 2]
        await storage.add_item(
            chat_id=1, created_by=42, name=name, canonical_name=name, canonical_key=name
        )
    await storage.set_cached_categories(categories_by_name=by_name, ttl_seconds=60)

    await dispatcher.feed_update(bot, tg.make_text_update("/list"))

    pages = tg.sent_message_texts(session)
    assert len(pages) > 1
    text = "\n".join(pages)
    positions = []
    for category in categories:
        assert category not in text
        positions.append(text.index(escape(category)))
        positions.extend(
            text.index(name) for name, group in by_name.items() if group == category
        )
    assert positions == sorted(positions)


async def test_voice_add_pages_track_only_visible_items(tmp_path):
    import json

    storage, dispatcher, session, bot = await tg.build_inline_test_context(tmp_path)
    names = [f"product {i:02d} " + "a" * 95 for i in range(45)]
    pending = await storage.create_pending_confirmation(
        chat_id=1, user_id=42, source_message_id=9, items_json=json.dumps(names)
    )
    first_send_id = session.next_message_id + 1

    await dispatcher.feed_update(bot, callback(f"voice_confirm:add:{pending}", 10))

    assert len(tg.callback_answers(session)) == 1
    items = await storage.list_items(chat_id=1)
    assert sorted(item.name for item in items) == names
    (edit,) = [m for m in session.requests if isinstance(m, EditMessageText)]
    assert edit.message_id == 10
    sends = [m for m in session.requests if isinstance(m, SendMessage)]
    assert sends
    shown = []
    for message_id, page in [(10, edit), *enumerate(sends, first_send_id)]:
        assert page.chat_id == 1 and 0 < len(page.text) <= 4096
        visible = [item.id for item in items if item.name in page.text]
        assert visible
        tracked = await storage.get_bot_message(chat_id=1, message_id=message_id)
        assert tracked["kind"] == "added"
        assert sorted(map(int, tracked["item_ids"].split(","))) == sorted(visible)
        shown.extend(visible)
    assert sorted(shown) == sorted(item.id for item in items)


async def test_same_second_undo_targets_last_delivered_voice_page(tmp_path, monkeypatch):
    import json

    storage, dispatcher, session, bot = await tg.build_inline_test_context(tmp_path)
    monkeypatch.setattr("honeybuy_tg.storage.utc_now", lambda: "2026-01-01T12:00:00+00:00")
    await dispatcher.feed_update(bot, tg.make_text_update("/add milk"))
    assert session.next_message_id > 50
    session.requests.clear()

    names = [f"product {i:02d} " + "a" * 95 for i in range(45)]
    pending = await storage.create_pending_confirmation(
        chat_id=1, user_id=42, source_message_id=9, items_json=json.dumps(names)
    )
    fail_requests(monkeypatch, session, SendMessage, TelegramNetworkError, "timeout")
    await dispatcher.feed_update(bot, callback(f"voice_confirm:add:{pending}", 50))

    (edit,) = [m for m in session.requests if isinstance(m, EditMessageText)]
    assert edit.message_id == 50
    (continuation,) = tg.sent_message_texts(session)
    unseen = {name for name in names if name in continuation}
    assert unseen and unseen < set(names)
    assert set(names) - unseen == {name for name in names if name in edit.text}

    await dispatcher.feed_update(
        bot, tg.make_text_update("отмени", update_id=3, message_id=102)
    )

    remaining = {item.name for item in await storage.list_items(chat_id=1)}
    assert remaining == {"milk"} | unseen
    latest = await storage.get_latest_bot_message(chat_id=1, kind="added")
    assert latest["message_id"] == 50


async def test_shop_button_limit_and_refresh_on_later_page(tmp_path):
    storage, dispatcher, session, bot = await tg.build_inline_test_context(tmp_path)
    names = {}
    for i in range(105):
        name = f"food{i:03d}"
        item = await storage.add_item(
            chat_id=1, created_by=42, name=name, canonical_name=name, canonical_key=name
        )
        names[item.id] = name
    first_id = session.next_message_id + 1

    await dispatcher.feed_update(bot, tg.make_text_update("/shop"))

    pages = [m for m in session.requests if isinstance(m, SendMessage)]
    assert len(pages) > 1
    all_ids = []
    for message_id, page in enumerate(pages, first_id):
        buttons = [b for row in page.reply_markup.inline_keyboard for b in row]
        assert 1 <= len(buttons) <= 100
        rows = await storage.get_shop_session_items(chat_id=1, message_id=message_id)
        ids = {row["item_id"] for row in rows}
        assert sorted(b.callback_data for b in buttons) == sorted(
            f"shop_bought:{key}" for key in ids
        )
        all_ids.extend(ids)
    assert sorted(all_ids) == sorted(names)

    target = buttons[-1].callback_data
    checked_id = int(target.split(":")[1])
    await dispatcher.feed_update(bot, callback(target, message_id))

    (edit,) = [m for m in session.requests if isinstance(m, EditMessageText)]
    assert edit.message_id == message_id
    assert "✅" in edit.text and names[checked_id] in edit.text
    refreshed = await storage.get_shop_session_items(chat_id=1, message_id=message_id)
    assert {r["item_id"]: bool(r["checked"]) for r in refreshed} == {
        key: key == checked_id for key in ids
    }
