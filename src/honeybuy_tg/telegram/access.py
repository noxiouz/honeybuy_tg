"""Access checks for Telegram users and chat-scoped updates."""

from collections.abc import Awaitable, Callable
from enum import Enum, auto
from typing import Any

from aiogram import BaseMiddleware
from aiogram.dispatcher.flags import get_flag
from aiogram.types import CallbackQuery, Message, TelegramObject

from honeybuy_tg.config import Settings
from honeybuy_tg.telegram import delivery
from honeybuy_tg.telegram.context import TelegramContext


def is_owner_user(*, user_id: int, username: str | None, settings: Settings) -> bool:
    if settings.owner_user_id is not None and user_id == settings.owner_user_id:
        return True
    owner_username = settings.normalized_owner_username
    if owner_username is None or username is None:
        return False
    return username.casefold() == owner_username


def is_allowed_user(*, user_id: int, username: str | None, settings: Settings) -> bool:
    return user_id in settings.allowed_users or is_owner_user(
        user_id=user_id,
        username=username,
        settings=settings,
    )


async def is_allowed_message(message: Message, honeybuy: TelegramContext) -> bool:
    if message.from_user is None:
        return False

    user_id = message.from_user.id
    chat_id = message.chat.id

    if message.chat.type != "private" and await honeybuy.storage.is_chat_authorized(
        chat_id
    ):
        return True

    if not is_allowed_user(
        user_id=user_id,
        username=message.from_user.username,
        settings=honeybuy.settings,
    ):
        await honeybuy.storage.log_event(
            chat_id=chat_id,
            user_id=user_id,
            telegram_message_id=message.message_id,
            input_type="text",
            raw_text=message.text,
            status="ignored",
            error="unauthorized_user",
        )
        return False

    if message.chat.type == "private":
        return True

    return False


async def require_allowed(honeybuy: TelegramContext, message: Message) -> bool:
    if await is_allowed_message(message, honeybuy):
        return True
    if message.from_user and is_owner_user(
        user_id=message.from_user.id,
        username=message.from_user.username,
        settings=honeybuy.settings,
    ):
        await delivery.send(
            message, "Chat is not authorized yet. Send /authorize first."
        )
    return False


async def require_allowed_callback(
    honeybuy: TelegramContext, callback: CallbackQuery
) -> bool:
    if (
        not isinstance(callback.message, Message)
        or callback.inline_message_id is not None
    ):
        await delivery.ack(callback, "Invalid message", show_alert=True)
        return False
    if (
        callback.message.chat.type != "private"
        and await honeybuy.storage.is_chat_authorized(callback.message.chat.id)
    ):
        return True
    if not is_allowed_user(
        user_id=callback.from_user.id,
        username=callback.from_user.username,
        settings=honeybuy.settings,
    ):
        await delivery.ack(callback, "Not allowed", show_alert=True)
        return False
    if callback.message.chat.type == "private":
        return True
    await delivery.ack(callback, "Chat is not authorized", show_alert=True)
    return False


class Access(Enum):
    CHAT = auto()
    OWNER = auto()
    BOOTSTRAP = auto()
    PUBLIC = auto()
    INLINE_DESTINATION = auto()


class AccessMiddleware(BaseMiddleware):
    """Apply the matched handler's policy, defaulting to the event chat."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        honeybuy: TelegramContext = data["honeybuy"]
        policy = get_flag(data, "access", default=Access.CHAT)
        if policy is Access.PUBLIC:
            return await handler(event, data)
        if not isinstance(event, (Message, CallbackQuery)):
            return None

        if policy in (Access.OWNER, Access.BOOTSTRAP):
            actor = event.from_user
            if actor is None or not is_owner_user(
                user_id=actor.id, username=actor.username, settings=honeybuy.settings
            ):
                if isinstance(event, CallbackQuery):
                    await delivery.ack(
                        event, get_flag(data, "owner_alert"), show_alert=True
                    )
                return None

        if isinstance(event, Message):
            if policy is not Access.BOOTSTRAP and not await require_allowed(
                honeybuy, event
            ):
                return None
        elif policy is not Access.INLINE_DESTINATION:
            if not await require_allowed_callback(honeybuy, event):
                return None
        return await handler(event, data)
