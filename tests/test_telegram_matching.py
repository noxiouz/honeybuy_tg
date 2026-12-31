import pytest
from aiogram.methods import EditMessageText

from honeybuy_tg.models import ItemStatus
from tests.test_telegram_bot import (
    build_inline_test_context,
    callback_answers,
    make_text_update,
    sent_message_texts,
)
from tests.test_telegram_callbacks import callback

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("command", "status"),
    [("/remove", ItemStatus.REMOVED), ("/bought", ItemStatus.BOUGHT)],
)
async def test_slash_changes_only_exact_item(tmp_path, command, status):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    for name in ("сыр", "сырники", "сливочный сыр"):
        await storage.add_item(chat_id=42, name=name, created_by=42)

    await dispatcher.feed_update(bot, make_text_update(f"{command} сыр", chat_id=42))

    assert [i.name for i in await storage.list_items(chat_id=42, status=status)] == [
        "сыр"
    ]
    assert "сырники" not in " ".join(sent_message_texts(session))


@pytest.mark.parametrize(
    "text",
    [
        "/remove сыр",
        "/bought сыр",
        "удали хлеб и сыр",
        "купил хлеб и сыр",
        "удали хлеб и чай",
        "купил хлеб и чай",
    ],
)
async def test_unresolved_name_rejects_entire_action(tmp_path, text):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    names = {"хлеб", "сырники", "сливочный сыр"}
    for name in names:
        await storage.add_item(chat_id=42, name=name, created_by=42)

    await dispatcher.feed_update(bot, make_text_update(text, chat_id=42))

    assert {i.name for i in await storage.list_items(chat_id=42)} == names
    reply = " ".join(sent_message_texts(session)).casefold()
    assert "exact" in reply
    assert "marked bought" not in reply and "removed" not in reply


async def test_unresolved_voice_bought_stays_pending_until_cancel(tmp_path):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    names = {"хлеб", "сырники", "сливочный сыр"}
    for name in names:
        await storage.add_item(chat_id=42, name=name, created_by=42)
    pending = await storage.create_pending_confirmation(
        chat_id=42, user_id=42, source_message_id=11, items_json='["хлеб", "сыр"]'
    )
    for tap in ("first", "repeat"):
        await dispatcher.feed_update(
            bot, callback(f"voice_confirm:bought:{pending}", query_id=tap)
        )
        assert {i.name for i in await storage.list_items(chat_id=42)} == names
        assert await storage.get_pending_confirmation(
            chat_id=42, confirmation_id=pending
        )
        assert "exact" in callback_answers(session)[-1].text.casefold()
    assert not any(isinstance(r, EditMessageText) for r in session.requests)

    await dispatcher.feed_update(
        bot, callback(f"voice_confirm:cancel:{pending}", query_id="cancel")
    )
    assert not await storage.get_pending_confirmation(
        chat_id=42, confirmation_id=pending
    )
    assert [a.callback_query_id for a in callback_answers(session)] == [
        "first",
        "repeat",
        "cancel",
    ]


async def test_voice_bought_checks_requester_chat_and_replay(tmp_path):
    storage, dispatcher, session, bot = await build_inline_test_context(tmp_path)
    await storage.authorize_chat(
        chat_id=-5, chat_type="supergroup", title="Home", authorized_by=42
    )
    original = await storage.add_item(chat_id=-5, name="сыр", created_by=42)
    private = await storage.add_item(chat_id=42, name="сыр", created_by=42)
    pending = await storage.create_pending_confirmation(
        chat_id=-5, user_id=42, source_message_id=11, items_json='["сыр"]'
    )
    data = f"voice_confirm:bought:{pending}"
    await dispatcher.feed_update(
        bot, callback(data, chat_id=-5, user_id=7, query_id="member")
    )
    await dispatcher.feed_update(bot, callback(data, query_id="private"))
    assert await storage.get_pending_confirmation(chat_id=-5, confirmation_id=pending)
    assert await storage.list_items(chat_id=-5) == [original]
    assert await storage.list_items(chat_id=42) == [private]

    await dispatcher.feed_update(bot, callback(data, chat_id=-5, query_id="owner"))
    assert not await storage.get_pending_confirmation(
        chat_id=-5, confirmation_id=pending
    )
    assert (
        await storage.get_item(chat_id=-5, item_id=original.id)
    ).status == ItemStatus.BOUGHT
    newer = await storage.add_item(chat_id=-5, name="сыр", created_by=42)
    await dispatcher.feed_update(bot, callback(data, chat_id=-5, query_id="replay"))
    assert await storage.list_items(chat_id=-5) == [newer]
    answers = callback_answers(session)
    assert [a.callback_query_id for a in answers] == [
        "member",
        "private",
        "owner",
        "replay",
    ]
    assert answers[0].text == "Only the requester can confirm this"
    assert answers[1].text == answers[3].text == "This confirmation is no longer active"
    assert answers[2].text == "Marked bought"
    assert sum(isinstance(r, EditMessageText) for r in session.requests) == 1
