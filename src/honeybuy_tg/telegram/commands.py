import logging

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import (
    ChatMemberUpdated,
    Message,
)

from honeybuy_tg.telegram import delivery
from honeybuy_tg.telegram.access import is_owner_user, require_allowed
from honeybuy_tg.telegram.context import TelegramContext

logger = logging.getLogger("honeybuy_tg.telegram_bot")


def command_argument(text: str | None, command: str) -> str:
    if not text:
        return ""
    first, _, rest = text.partition(" ")
    if first.split("@", 1)[0] != command:
        return ""
    return rest.strip()


def help_text() -> str:
    return "\n".join(
        [
            "Send /authorize in the target chat first.",
            "/list - show active shopping items",
            "/shop - shopping checklist mode",
            "/add milk - add an item",
            "/remove milk - remove matching active items",
            "/bought milk - mark matching active items as bought",
            "/clear_bought - clear bought items",
            "/clear - clear the whole active list with confirmation",
            "/recipes - show saved recipes",
            "/recipe_alias pancakes = breakfast - add a recipe alias",
            "/delete_recipe solyanka - delete a saved recipe",
            "/text_parse_mode - configure natural text parsing in this chat",
            "Reply to a voice message with @bot_username to reanalyze it",
            "/whoami - show user and chat IDs",
        ]
    )


async def on_my_chat_member(
    event: ChatMemberUpdated, honeybuy: TelegramContext, bot: Bot
) -> None:
    new_status = event.new_chat_member.status
    if new_status not in {"member", "administrator"}:
        return

    actor = event.from_user
    if is_owner_user(
        user_id=actor.id,
        username=actor.username,
        settings=honeybuy.settings,
    ):
        return

    logger.warning(
        "Leaving unauthorized chat %s after add by user %s",
        event.chat.id,
        actor.id,
    )
    await bot.leave_chat(event.chat.id)


async def whoami(message: Message) -> None:
    if message.from_user is None:
        return
    await delivery.send(
        message,
        f"user_id={message.from_user.id}\n"
        f"chat_id={message.chat.id}\n"
        f"chat_type={message.chat.type}",
    )


async def start(message: Message, honeybuy: TelegramContext) -> None:
    if not await require_allowed(honeybuy, message):
        return
    await delivery.send(message, help_text())


async def help_command(message: Message, honeybuy: TelegramContext) -> None:
    if not await require_allowed(honeybuy, message):
        return
    await delivery.send(message, help_text())


async def authorize(message: Message, honeybuy: TelegramContext) -> None:
    if message.from_user is None:
        return
    if not is_owner_user(
        user_id=message.from_user.id,
        username=message.from_user.username,
        settings=honeybuy.settings,
    ):
        return

    await honeybuy.storage.authorize_chat(
        chat_id=message.chat.id,
        chat_type=message.chat.type,
        title=message.chat.title or message.chat.username or str(message.chat.id),
        authorized_by=message.from_user.id,
    )
    await delivery.send(message, "Chat authorized.")


def build_router() -> Router:
    router = Router(name="commands")
    router.my_chat_member.register(on_my_chat_member)
    router.message.register(whoami, Command("whoami"))
    router.message.register(start, Command("start"))
    router.message.register(help_command, Command("help"))
    router.message.register(authorize, Command("authorize"))
    return router
