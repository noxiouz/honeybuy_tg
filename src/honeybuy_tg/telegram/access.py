"""Access checks for Telegram users and chat-scoped updates."""

from aiogram.types import CallbackQuery, Message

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
