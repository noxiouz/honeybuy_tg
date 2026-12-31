from unittest.mock import Mock

import pytest
from aiogram.types import Update

from tests.test_telegram_bot import build_inline_test_context, callback_answers

pytestmark = pytest.mark.asyncio


def callback(data, *, context="local", user_id=42, chat_id=42, query_id="tap"):
    query = {
        "id": query_id,
        "from": {"id": user_id, "first_name": "User", "is_bot": False},
        "chat_instance": "source",
        "data": data,
    }
    if context != "inline":
        query["message"] = {
            "message_id": 50,
            "date": 0 if context == "inaccessible" else 1700000000,
            "chat": {"id": chat_id, "type": "private" if chat_id > 0 else "supergroup"},
        }
    if context in {"inline", "mixed"}:
        query["inline_message_id"] = "other"
    return Update.model_validate({"update_id": 1, "callback_query": query})


@pytest.mark.parametrize(
    ("prefix", "status"),
    [("bought", "bought"), ("remove", "removed"), ("shop_bought", "bought")],
)
async def test_legacy_item_buttons(tmp_path, prefix, status):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    item = await storage.add_item(chat_id=42, name="milk", created_by=42)
    if prefix == "shop_bought":
        await storage.create_shop_session(
            chat_id=42, message_id=50, items=[(item.id, "milk")]
        )

    await dispatcher.feed_update(bot, callback(f"{prefix}:{item.id}"))

    assert len(callback_answers(session)) == 1
    assert (await storage.get_item(chat_id=42, item_id=item.id)).status.value == status
    if prefix == "shop_bought":
        rows = await storage.get_shop_session_items(chat_id=42, message_id=50)
        assert rows[0]["checked"]


@pytest.mark.parametrize(
    "data",
    [
        "bought:",
        "remove:abc",
        "shop_bought:1:2",
        "remove:0",
        "bought:-1",
        "bought:01",
        "remove:+1",
        "bought:１",
        "remove: 1",
        "bought:9223372036854775808",
        "voice_confirm:add",
        "voice_confirm:unknown:1",
        "voice_confirm:add:01",
        "recipe_overwrite:confirm:9223372036854775808",
        "text_parse_mode:OFF",
        "clear_list:confirm:extra",
    ],
)
async def test_invalid_button_is_acknowledged_without_changes(tmp_path, data):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    item = await storage.add_item(chat_id=42, name="milk", created_by=42)
    pending = await storage.create_pending_confirmation(
        chat_id=42, user_id=42, source_message_id=11, items_json='["tea"]'
    )

    await dispatcher.feed_update(bot, callback(data))

    assert await storage.list_items(chat_id=42) == [item]
    assert await storage.get_pending_confirmation(chat_id=42, confirmation_id=pending)
    assert len(callback_answers(session)) == 1
    assert session.requests == callback_answers(session)


@pytest.mark.parametrize("context", ["mixed", "inline", "inaccessible"])
async def test_local_button_requires_accessible_chat_message(tmp_path, context):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    item = await storage.add_item(chat_id=42, name="milk", created_by=42)

    await dispatcher.feed_update(bot, callback(f"remove:{item.id}", context=context))

    assert await storage.list_items(chat_id=42) == [item]
    assert len(callback_answers(session)) == 1
    assert session.requests == callback_answers(session)


async def test_shop_button_requires_item_in_this_message(tmp_path):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    item = await storage.add_item(chat_id=42, name="milk", created_by=42)
    other = await storage.add_item(chat_id=42, name="tea", created_by=42)
    await storage.create_shop_session(
        chat_id=42, message_id=49, items=[(item.id, "milk")]
    )
    await storage.create_shop_session(
        chat_id=42, message_id=50, items=[(other.id, "tea")]
    )

    await dispatcher.feed_update(bot, callback(f"shop_bought:{item.id}"))

    assert (await storage.get_item(chat_id=42, item_id=item.id)) == item
    assert len(callback_answers(session)) == 1


async def test_legacy_voice_add_requires_requester_and_chat_and_applies_once(tmp_path):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    await storage.authorize_chat(
        chat_id=-5, chat_type="supergroup", title="Home", authorized_by=42
    )
    pending = await storage.create_pending_confirmation(
        chat_id=-5, user_id=42, source_message_id=11, items_json='["milk"]'
    )
    data = f"voice_confirm:add:{pending}"

    await dispatcher.feed_update(
        bot, callback(data, chat_id=-5, user_id=7, query_id="member")
    )
    await dispatcher.feed_update(bot, callback(data, query_id="private"))
    assert await storage.get_pending_confirmation(chat_id=-5, confirmation_id=pending)
    assert not await storage.list_items(chat_id=42)
    assert not await storage.list_items(chat_id=-5)

    for query_id in ("requester", "replay"):
        await dispatcher.feed_update(bot, callback(data, chat_id=-5, query_id=query_id))

    assert [item.name for item in await storage.list_items(chat_id=-5)] == ["milk"]
    assert not await storage.get_pending_confirmation(
        chat_id=-5, confirmation_id=pending
    )
    answers = callback_answers(session)
    assert [a.callback_query_id for a in answers] == [
        "member",
        "private",
        "requester",
        "replay",
    ]
    assert answers[0].text == "Only the requester can confirm this"


@pytest.mark.parametrize("action", ["add", "cancel"])
async def test_voice_button_cannot_claim_recipe_confirmation(tmp_path, action):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    pending = await storage.create_pending_confirmation(
        chat_id=42,
        user_id=42,
        source_message_id=11,
        items_json='{"type":"recipe_overwrite"}',
    )

    await dispatcher.feed_update(bot, callback(f"voice_confirm:{action}:{pending}"))

    assert await storage.get_pending_confirmation(chat_id=42, confirmation_id=pending)
    assert not await storage.list_items(chat_id=42)
    assert len(callback_answers(session)) == 1


@pytest.mark.parametrize("data", ["text_parse_mode:off", "clear_list:confirm"])
async def test_owner_buttons_in_authorized_group(tmp_path, data):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    await storage.authorize_chat(
        chat_id=-5, chat_type="supergroup", title="Home", authorized_by=42
    )
    item = await storage.add_item(chat_id=-5, name="milk", created_by=42)

    await dispatcher.feed_update(
        bot, callback(data, chat_id=-5, user_id=7, query_id="member")
    )
    assert await storage.list_items(chat_id=-5) == [item]
    assert await storage.get_chat_text_parse_mode(chat_id=-5) is None

    await dispatcher.feed_update(bot, callback(data, chat_id=-5, query_id="owner"))
    assert [a.callback_query_id for a in callback_answers(session)] == [
        "member",
        "owner",
    ]
    if data == "clear_list:confirm":
        assert not await storage.list_items(chat_id=-5)
    else:
        assert await storage.get_chat_text_parse_mode(chat_id=-5) == "off"


async def test_callback_metrics_bound_unknown_payloads(tmp_path, monkeypatch):
    counter = Mock()
    monkeypatch.setattr("honeybuy_tg.metrics.TELEGRAM_MESSAGES", counter)
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    item = await storage.add_item(chat_id=42, name="milk", created_by=42)
    payloads = ["private-text", "arbitrary-prefix:123", f"bought:{item.id}"]

    for index, data in enumerate(payloads, start=1):
        await dispatcher.feed_update(bot, callback(data, query_id=str(index)))
        assert counter.labels.return_value.inc.call_count == index
        assert len(callback_answers(session)) == index

    assert [call.kwargs["kind"] for call in counter.labels.call_args_list] == [
        "callback",
        "callback",
        "callback:bought",
    ]


@pytest.mark.parametrize(
    ("prefix", "status"), [("bought", "bought"), ("remove", "removed")]
)
@pytest.mark.parametrize(
    ("chat_id", "user_id", "denial"),
    [(7, 7, "Not allowed"), (-5, 42, "Chat is not authorized"), (-6, 7, None)],
)
async def test_item_button_chat_access(
    tmp_path, prefix, status, chat_id, user_id, denial
):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    await storage.authorize_chat(
        chat_id=-6, chat_type="supergroup", title="Home", authorized_by=42
    )
    item = await storage.add_item(chat_id=chat_id, name="milk", created_by=user_id)
    private = await storage.add_item(chat_id=42, name="milk", created_by=42)

    await dispatcher.feed_update(
        bot, callback(f"{prefix}:{item.id}", chat_id=chat_id, user_id=user_id)
    )

    [answer] = callback_answers(session)
    if denial:
        assert answer.text == denial and answer.show_alert
        assert session.requests == [answer]
        assert await storage.list_items(chat_id=chat_id) == [item]
    else:
        updated = await storage.get_item(chat_id=chat_id, item_id=item.id)
        assert updated.status.value == status
        await dispatcher.feed_update(
            bot,
            callback(
                f"{prefix}:{private.id}",
                chat_id=chat_id,
                user_id=user_id,
                query_id="foreign",
            ),
        )
        assert [a.callback_query_id for a in callback_answers(session)] == [
            "tap",
            "foreign",
        ]
    assert await storage.list_items(chat_id=42) == [private]
