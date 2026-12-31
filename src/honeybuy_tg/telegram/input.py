import json
import re

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from honeybuy_tg.parser import ParsedAction
from honeybuy_tg.storage import Storage
from honeybuy_tg.telegram import callbacks, delivery
from honeybuy_tg.telegram.access import (
    is_owner_user,
    require_allowed,
    require_allowed_callback,
)
from honeybuy_tg.telegram.commands import command_argument
from honeybuy_tg.telegram.context import TelegramContext
from honeybuy_tg.telegram.recipes import apply_recipe_command
from honeybuy_tg.telegram.shopping import (
    apply_parsed_command,
    apply_reply_context_command,
)
from honeybuy_tg.telegram.voice import (
    VoiceSourceMessage,
    has_reply_context,
    parse_text_with_ai_fallback,
    process_voice_source,
    react_to_handled_messages,
    reply_text_parse_source_message,
    source_message_text,
    voice_reanalysis_source_message,
)


def is_voice_reanalysis_request(
    text: str | None,
    *,
    bot_username: str | None,
) -> bool:
    text = (text or "").casefold()
    if not text:
        return False
    if is_explicit_voice_reanalysis_command(text):
        return True

    if bot_username is None:
        return False
    return f"@{bot_username.casefold()}" in text


def is_explicit_voice_reanalysis_command(text: str | None) -> bool:
    text = (text or "").casefold()
    return text.startswith("/reanalyze") or text.startswith("/voice")


def should_parse_text_message(
    text: str | None,
    *,
    bot_username: str | None,
    mode: str,
) -> bool:
    if not text or text.startswith("/"):
        return False
    if mode == "off":
        return False
    if mode == "all":
        return True
    if mode == "mention":
        return (
            bot_username is not None
            and f"@{bot_username.casefold()}" in text.casefold()
        )
    return False


def strip_bot_mention(text: str | None, *, bot_username: str | None) -> str:
    if not text:
        return ""
    if bot_username is None:
        return text
    stripped, count = re.subn(
        rf"@{re.escape(bot_username)}\b[,;:.!?]*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    if count == 0:
        return text.strip()
    return stripped.strip(" \t\r\n,;:.!?")


async def get_effective_text_parse_mode(
    *,
    storage: Storage,
    chat_id: int,
    default_mode: str,
) -> str:
    return await storage.get_chat_text_parse_mode(chat_id=chat_id) or default_mode


def text_parse_mode_text(mode: str) -> str:
    descriptions = {
        "off": "Natural text parsing is off in this chat.",
        "mention": "Natural text parsing runs only when you mention the bot.",
        "all": "Natural text parsing runs for all non-command text in this chat.",
    }
    return descriptions[mode]


def text_parse_mode_keyboard(current_mode: str) -> InlineKeyboardMarkup:
    rows = []
    for mode, label in (
        ("off", "Off"),
        ("mention", "Mention"),
        ("all", "All"),
    ):
        prefix = "* " if mode == current_mode else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{prefix}{label}",
                    callback_data=callbacks.TextParseMode(mode=mode).pack(),
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def text_parse_mode(message: Message, honeybuy: TelegramContext) -> None:
    if message.from_user is None:
        return
    if not is_owner_user(
        user_id=message.from_user.id,
        username=message.from_user.username,
        settings=honeybuy.settings,
    ):
        return
    if not await require_allowed(honeybuy, message):
        return

    requested_mode = command_argument(message.text, "/text_parse_mode")
    if requested_mode:
        if requested_mode not in {"off", "mention", "all"}:
            await delivery.send(message, "Usage: /text_parse_mode off|mention|all")
            return
        await honeybuy.storage.set_chat_text_parse_mode(
            chat_id=message.chat.id,
            mode=requested_mode,
            updated_by=message.from_user.id,
        )
        await delivery.send(
            message,
            text_parse_mode_text(requested_mode),
            reply_markup=text_parse_mode_keyboard(requested_mode),
        )
        return

    current_mode = await get_effective_text_parse_mode(
        storage=honeybuy.storage,
        chat_id=message.chat.id,
        default_mode=honeybuy.settings.text_parse_mode,
    )
    await delivery.send(
        message,
        text_parse_mode_text(current_mode),
        reply_markup=text_parse_mode_keyboard(current_mode),
    )


async def text_message(message: Message, honeybuy: TelegramContext, bot: Bot) -> None:
    bot_user = await bot.me()
    text_parse_mode = await get_effective_text_parse_mode(
        storage=honeybuy.storage,
        chat_id=message.chat.id,
        default_mode=honeybuy.settings.text_parse_mode,
    )
    if is_voice_reanalysis_request(
        message.text,
        bot_username=bot_user.username,
    ) and has_reply_context(message):
        voice_source = voice_reanalysis_source_message(message)
        if voice_source is not None:
            await process_voice_source(
                honeybuy,
                command_message=message,
                voice_message=voice_source,
                bot=bot,
                source="reply_mention",
            )
            return
        if is_explicit_voice_reanalysis_command(message.text):
            await delivery.send(message, "Reply to a voice message and mention me.")
            return

    if is_explicit_voice_reanalysis_command(message.text):
        await delivery.send(message, "Reply to a voice message and mention me.")
        return

    if should_parse_text_message(
        message.text,
        bot_username=bot_user.username,
        mode=text_parse_mode,
    ):
        if not await require_allowed(honeybuy, message):
            return
        source_message: VoiceSourceMessage = message
        parsed_text = strip_bot_mention(message.text, bot_username=bot_user.username)
        if not parsed_text:
            reply_source = reply_text_parse_source_message(message)
            if reply_source is not None:
                source_message = reply_source
                parsed_text = source_message_text(reply_source)
        if await apply_recipe_command(honeybuy, message, parsed_text, source="text"):
            await react_to_handled_messages(
                bot=bot,
                command_message=message,
                source_message=source_message,
            )
            return
        parsed = await parse_text_with_ai_fallback(honeybuy, parsed_text)
        handled_reply_context = await apply_reply_context_command(
            honeybuy,
            message=message,
            parsed=parsed,
            text=parsed_text,
        )
        if handled_reply_context:
            await react_to_handled_messages(
                bot=bot,
                command_message=message,
                source_message=source_message,
            )
            return
        if parsed.action != ParsedAction.UNKNOWN:
            await react_to_handled_messages(
                bot=bot,
                command_message=message,
                source_message=source_message,
            )
            await apply_parsed_command(honeybuy, message, parsed)
            await honeybuy.storage.log_event(
                chat_id=message.chat.id,
                user_id=message.from_user.id if message.from_user else 0,
                telegram_message_id=message.message_id,
                input_type="text",
                raw_text=message.text,
                ai_result_json=json.dumps(
                    {
                        "action": parsed.action.value,
                        "items": list(parsed.items),
                        "needs_confirmation": parsed.needs_confirmation,
                    },
                    ensure_ascii=False,
                ),
                status="ok",
            )


async def text_parse_mode_callback(
    callback: CallbackQuery,
    honeybuy: TelegramContext,
    callback_data: callbacks.TextParseMode,
) -> None:
    if not is_owner_user(
        user_id=callback.from_user.id,
        username=callback.from_user.username,
        settings=honeybuy.settings,
    ):
        await delivery.ack(callback, "Only the owner can change this", show_alert=True)
        return
    if not await require_allowed_callback(honeybuy, callback):
        return

    mode = callback_data.mode
    current_mode = await get_effective_text_parse_mode(
        storage=honeybuy.storage,
        chat_id=callback.message.chat.id,
        default_mode=honeybuy.settings.text_parse_mode,
    )
    if mode == current_mode:
        await delivery.ack(callback, "Already selected")
        return

    await honeybuy.storage.set_chat_text_parse_mode(
        chat_id=callback.message.chat.id,
        mode=mode,
        updated_by=callback.from_user.id,
    )
    await delivery.ack(callback, "Updated")
    await delivery.edit(
        callback.message,
        text_parse_mode_text(mode),
        reply_markup=text_parse_mode_keyboard(mode),
    )


async def invalid_callback(callback: CallbackQuery) -> None:
    prefix = (callback.data or "").partition(":")[0]
    error = {
        "inline_capture": "Invalid inline confirmation",
        "recipe_overwrite": "Invalid recipe confirmation",
        "text_parse_mode": "Unknown mode",
    }.get(prefix, "Unknown action")
    await delivery.ack(callback, error, show_alert=True)


def build_settings_router() -> Router:
    router = Router(name="text_settings")
    router.message.register(text_parse_mode, Command("text_parse_mode"))
    router.callback_query.register(
        text_parse_mode_callback, callbacks.TextParseMode.filter()
    )
    return router


def build_router() -> Router:
    # Register only after every command and typed callback router.
    router = Router(name="input")
    router.message.register(text_message, F.text)
    router.callback_query.register(invalid_callback)
    return router
