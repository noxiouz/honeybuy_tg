"""Inline capture always resolves access and isolation by destination."""

import logging
import secrets
from datetime import timedelta

from aiogram import Bot, Router
from aiogram.enums import ChatMemberStatus
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
)

from honeybuy_tg.metrics import record_shopping_action
from honeybuy_tg.telegram import callbacks, delivery
from honeybuy_tg.telegram.access import Access, is_allowed_user
from honeybuy_tg.telegram.context import TelegramContext

logger = logging.getLogger("honeybuy_tg.telegram_bot")

INLINE_CAPTURE_QUERY_MAX_CHARACTERS = 256
INLINE_CAPTURE_RESULT_LIMIT = 50
INLINE_CAPTURE_GROUP_CANDIDATE_LIMIT = 50
INLINE_CAPTURE_PENDING_LIMIT = 100
INLINE_CAPTURE_TTL = timedelta(minutes=5)


async def has_inline_group_capability(
    honeybuy: TelegramContext,
    *,
    bot: Bot,
    bot_user_id: int,
    chat_id: int,
    requester_id: int,
) -> bool:
    authorized_chat = await honeybuy.storage.get_authorized_chat(chat_id)
    if authorized_chat is None or authorized_chat["chat_type"] not in {
        "group",
        "supergroup",
    }:
        return False
    try:
        bot_member = await bot.get_chat_member(
            chat_id=chat_id,
            user_id=bot_user_id,
        )
        if bot_member.status != ChatMemberStatus.ADMINISTRATOR:
            return False
        requester_member = await bot.get_chat_member(
            chat_id=chat_id,
            user_id=requester_id,
        )
    except Exception:
        return False

    if requester_member.status in {
        ChatMemberStatus.CREATOR,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.MEMBER,
    }:
        return True
    return (
        requester_member.status == ChatMemberStatus.RESTRICTED
        and requester_member.is_member is True
    )


async def has_inline_capture_capability(
    honeybuy: TelegramContext,
    *,
    bot: Bot,
    target_chat_id: int,
    target_kind: str,
    requester_id: int,
    requester_username: str | None,
) -> bool:
    if target_kind == "private":
        return target_chat_id == requester_id and is_allowed_user(
            user_id=requester_id,
            username=requester_username,
            settings=honeybuy.settings,
        )
    if target_kind not in {"group", "supergroup"}:
        return False
    try:
        bot_user_id = (await bot.me()).id
    except Exception:
        return False
    return await has_inline_group_capability(
        honeybuy,
        bot=bot,
        bot_user_id=bot_user_id,
        chat_id=target_chat_id,
        requester_id=requester_id,
    )


async def answer_empty_inline_query(inline_query: InlineQuery) -> None:
    await delivery.answer_inline(inline_query, [])


def inline_capture_result(
    *,
    token: str,
    item_text: str,
    destination_title: str,
) -> InlineQueryResultArticle:
    return InlineQueryResultArticle(
        id=token,
        title=destination_title,
        description="Confirm one item",
        input_message_content=InputTextMessageContent(
            message_text=f"Add to Honeybuy: {item_text}",
            parse_mode=None,
        ),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Confirm add",
                        callback_data=callbacks.InlineCapture(token=token).pack(),
                    )
                ]
            ]
        ),
    )


async def inline_capture_query(
    inline_query: InlineQuery, bot: Bot, honeybuy: TelegramContext
) -> None:
    raw_query = inline_query.query
    item_text = " ".join(raw_query.strip().split())
    if (
        not item_text
        or len(raw_query) > INLINE_CAPTURE_QUERY_MAX_CHARACTERS
        or len(item_text) > INLINE_CAPTURE_QUERY_MAX_CHARACTERS
    ):
        await answer_empty_inline_query(inline_query)
        return

    destinations: list[tuple[int, str, str]] = []
    requester = inline_query.from_user
    if is_allowed_user(
        user_id=requester.id,
        username=requester.username,
        settings=honeybuy.settings,
    ):
        destinations.append((requester.id, "private", "Add to my Honeybuy list"))

    group_chats = await honeybuy.storage.list_authorized_group_chats()
    if group_chats:
        try:
            bot_user_id = (await bot.me()).id
        except Exception:
            bot_user_id = None
        if bot_user_id is not None:
            for group_chat in group_chats[:INLINE_CAPTURE_GROUP_CANDIDATE_LIMIT]:
                if len(destinations) >= INLINE_CAPTURE_RESULT_LIMIT:
                    break
                chat_id = int(group_chat["chat_id"])
                if not await has_inline_group_capability(
                    honeybuy,
                    bot=bot,
                    bot_user_id=bot_user_id,
                    chat_id=chat_id,
                    requester_id=requester.id,
                ):
                    continue
                title = str(group_chat["title"] or "Authorized group").strip()
                destinations.append(
                    (
                        chat_id,
                        str(group_chat["chat_type"]),
                        f"Add to {title}",
                    )
                )

    now = honeybuy.now()
    prepared_results = [
        (secrets.token_urlsafe(24), target_chat_id, target_kind, destination_title)
        for target_chat_id, target_kind, destination_title in destinations
    ]
    try:
        await honeybuy.storage.create_inline_capture_intents(
            requester_id=requester.id,
            intents=[
                {
                    "token": token,
                    "target_chat_id": target_chat_id,
                    "target_kind": target_kind,
                    "item_text": item_text,
                }
                for token, target_chat_id, target_kind, _ in prepared_results
            ],
            created_at=now,
            expires_at=now + INLINE_CAPTURE_TTL,
            pending_limit=INLINE_CAPTURE_PENDING_LIMIT,
        )
    except Exception:
        logger.exception("Failed to create inline capture intents")
        await answer_empty_inline_query(inline_query)
        return

    results = [
        inline_capture_result(
            token=token,
            item_text=item_text,
            destination_title=destination_title,
        )
        for token, _, _, destination_title in prepared_results
    ]
    await delivery.answer_inline(inline_query, results)


async def inline_capture_callback(
    callback: CallbackQuery,
    bot: Bot,
    callback_data: callbacks.InlineCapture,
    honeybuy: TelegramContext,
) -> None:
    if callback.message is not None or not callback.inline_message_id:
        await delivery.ack(callback, "Invalid inline confirmation", show_alert=True)
        return

    token = callback_data.token
    now = honeybuy.now()
    try:
        intent = await honeybuy.storage.get_inline_capture_intent(
            token=token,
            requester_id=callback.from_user.id,
            now=now,
        )
    except Exception:
        logger.exception("Failed to load inline capture intent")
        try:
            await delivery.ack(
                callback,
                "Inline confirmation is temporarily unavailable",
                show_alert=True,
            )
        except Exception:
            logger.exception("Failed to acknowledge unavailable inline confirmation")
        return
    if intent is None:
        await delivery.ack(
            callback, "Confirmation is no longer active", show_alert=True
        )
        return

    await delivery.ack(callback)
    target_chat_id = int(intent["target_chat_id"])
    target_kind = str(intent["target_kind"])

    async def requester_still_has_access(
        checked_chat_id: int,
        checked_kind: str,
    ) -> bool:
        return await has_inline_capture_capability(
            honeybuy,
            bot=bot,
            target_chat_id=checked_chat_id,
            target_kind=checked_kind,
            requester_id=callback.from_user.id,
            requester_username=callback.from_user.username,
        )

    async with honeybuy.isolation.lock_for(target_chat_id):
        if not await requester_still_has_access(target_chat_id, target_kind):
            return

        item = await honeybuy.service.apply_inline_capture(
            token=token,
            requester_id=callback.from_user.id,
            pre_apply_guard=requester_still_has_access,
        )
    if item is None:
        return

    record_shopping_action(action="add", source="inline_capture", count=1)
    await delivery.edit_inline(
        bot, callback.inline_message_id, f"Added to Honeybuy: {item.name}"
    )


def build_router() -> Router:
    router = Router(name="inline")
    router.inline_query.register(inline_capture_query)
    router.callback_query.register(
        inline_capture_callback,
        callbacks.InlineCapture.filter(),
        flags={"access": Access.INLINE_DESTINATION},
    )
    return router
