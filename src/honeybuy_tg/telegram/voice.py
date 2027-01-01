import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory

from aiogram import Bot, F, Router
from aiogram.types import (
    CallbackQuery,
    ExternalReplyInfo,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from honeybuy_tg.ai import ShoppingTextParser
from honeybuy_tg.metrics import (
    observe_voice_transcript_chars,
    record_voice_rejection,
)
from honeybuy_tg.parser import (
    ParsedAction,
    ParsedCommand,
    ambiguous_command,
    is_undo_added_request,
    parse_shopping_text,
    parsed_command_from_ai,
)
from honeybuy_tg.telegram import callbacks, delivery
from honeybuy_tg.telegram.context import TelegramContext
from honeybuy_tg.telegram.recipes import apply_recipe_command
from honeybuy_tg.telegram.shopping import (
    EXACT_NAME_HINT,
    answer_item_result,
    apply_parsed_command,
    apply_reply_context_command,
    ask_for_clarification,
    is_context_item_reference,
    is_last_added_reference,
)

logger = logging.getLogger("honeybuy_tg.telegram_bot")

HANDLED_MESSAGE_REACTION = "👀"


async def parse_text_command_with_ai_fallback(
    text: str,
    *,
    text_parser: ShoppingTextParser | None,
    default_action: ParsedAction | None = None,
) -> ParsedCommand:
    ai: ParsedCommand | None = None
    if text_parser is not None:
        try:
            ai = parsed_command_from_ai(await text_parser.parse(text))
        except Exception:
            logger.exception("Failed to parse shopping text with AI")

    if ai and ai.action != ParsedAction.UNKNOWN and ai.needs_confirmation:
        return ai
    local = parse_shopping_text(text, default_action=default_action)
    if local.ambiguous or local.repeated:
        return local
    if ai and ai.action != ParsedAction.UNKNOWN:
        if default_action is None and local.action not in {
            ParsedAction.UNKNOWN, ai.action
        }:
            return ambiguous_command()
        if (
            local.action in {ParsedAction.REMOVE_ITEMS, ParsedAction.MARK_BOUGHT}
            and not is_undo_added_request(text)
        ):
            if any(
                check(ai.items) != check(local.items)
                for check in (is_context_item_reference, is_last_added_reference)
            ):
                return ambiguous_command()
            # Preflight every explicit name even if the AI returned only a subset.
            if len(local.items) > 1:
                return local
        return ai
    if local.action == ParsedAction.UNKNOWN and ai and (
        ai.needs_confirmation or ai.clarification_question
    ):
        return ai
    return local


def parse_bare_voice_items(text: str) -> ParsedCommand | None:
    if parse_shopping_text(text).action != ParsedAction.UNKNOWN:
        return None

    candidate = parse_shopping_text(text, default_action=ParsedAction.ADD_ITEMS)
    if candidate.action == ParsedAction.ADD_ITEMS and candidate.items:
        return candidate
    return None


VoiceSourceMessage = Message | ExternalReplyInfo


def voice_reanalysis_source_message(message: Message) -> VoiceSourceMessage | None:
    if (
        message.reply_to_message is not None
        and message.reply_to_message.voice is not None
    ):
        return message.reply_to_message
    if message.external_reply is not None and message.external_reply.voice is not None:
        return message.external_reply
    return None


def reply_text_parse_source_message(message: Message) -> VoiceSourceMessage | None:
    for reply in (message.reply_to_message, message.external_reply):
        text = getattr(reply, "text", None)
        if isinstance(text, str) and text.strip():
            return reply
    return None


def source_message_text(source_message: VoiceSourceMessage) -> str:
    text = getattr(source_message, "text", None)
    return text.strip() if isinstance(text, str) else ""


def has_reply_context(message: Message) -> bool:
    return message.reply_to_message is not None or message.external_reply is not None


def voice_message_id(
    *,
    voice_message: VoiceSourceMessage,
    fallback_message: Message,
) -> int:
    message_id = voice_message.message_id
    if message_id is not None:
        return message_id
    return fallback_message.message_id


def voice_reply_context_message(*, voice_message: VoiceSourceMessage) -> Message | None:
    return getattr(voice_message, "reply_to_message", None)


def voice_confirmation_keyboard(confirmation_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Buy",
                    callback_data=callbacks.VoiceConfirm(
                        action="add", confirmation_id=confirmation_id
                    ).pack(),
                ),
                InlineKeyboardButton(
                    text="Bought",
                    callback_data=callbacks.VoiceConfirm(
                        action="bought", confirmation_id=confirmation_id
                    ).pack(),
                ),
                InlineKeyboardButton(
                    text="Cancel",
                    callback_data=callbacks.VoiceConfirm(
                        action="cancel", confirmation_id=confirmation_id
                    ).pack(),
                ),
            ]
        ]
    )


async def ask_voice_items_confirmation(
    honeybuy: TelegramContext,
    *,
    message: Message,
    voice_message: VoiceSourceMessage,
    transcript: str,
    items: tuple[str, ...],
) -> None:
    if message.from_user is None:
        return
    confirmation_id = await honeybuy.storage.create_pending_confirmation(
        chat_id=message.chat.id,
        user_id=message.from_user.id,
        source_message_id=voice_message_id(
            voice_message=voice_message,
            fallback_message=message,
        ),
        items_json=json.dumps(list(items), ensure_ascii=False),
    )
    await delivery.send(
        message,
        "Transcript: "
        f"{transcript}\n\n"
        "I found these items: "
        f"{', '.join(items)}\n"
        "What should I do?",
        reply_markup=voice_confirmation_keyboard(confirmation_id),
    )


async def parse_text_with_ai_fallback(
    honeybuy: TelegramContext,
    text: str,
    *,
    default_action: ParsedAction | None = None,
) -> ParsedCommand:
    return await parse_text_command_with_ai_fallback(
        text,
        text_parser=honeybuy.text_parser,
        default_action=default_action,
    )


async def react_to_source_message(
    *,
    bot: Bot,
    source_message: VoiceSourceMessage,
    fallback_chat_id: int,
) -> None:
    message_id = getattr(source_message, "message_id", None)
    if message_id is None:
        return
    chat = getattr(source_message, "chat", None)
    chat_id = chat.id if chat is not None else fallback_chat_id
    try:
        await delivery.react(bot, chat_id, message_id, HANDLED_MESSAGE_REACTION)
    except Exception:
        logger.warning(
            "Telegram rejected handled-message reaction chat_id=%s message_id=%s",
            chat_id,
            message_id,
            exc_info=True,
        )


async def react_to_handled_messages(
    *,
    bot: Bot,
    command_message: Message,
    source_message: VoiceSourceMessage,
) -> None:
    if source_message is not command_message:
        await react_to_source_message(
            bot=bot,
            source_message=command_message,
            fallback_chat_id=command_message.chat.id,
        )
    await react_to_source_message(
        bot=bot,
        source_message=source_message,
        fallback_chat_id=command_message.chat.id,
    )


async def process_voice_source(
    honeybuy: TelegramContext,
    *,
    command_message: Message,
    voice_message: VoiceSourceMessage,
    bot: Bot,
    source: str,
) -> None:
    if command_message.from_user is None or voice_message.voice is None:
        return
    source_message_id = voice_message_id(
        voice_message=voice_message,
        fallback_message=command_message,
    )
    logger.info(
        "Received voice processing request source=%s chat_id=%s user_id=%s "
        "voice_message_id=%s duration=%s file_size=%s",
        source,
        command_message.chat.id,
        command_message.from_user.id,
        source_message_id,
        voice_message.voice.duration,
        voice_message.voice.file_size,
    )
    if voice_message.voice.duration > honeybuy.settings.max_voice_duration_seconds:
        logger.info(
            "Rejecting voice message over duration limit chat_id=%s user_id=%s",
            command_message.chat.id,
            command_message.from_user.id,
        )
        record_voice_rejection("duration_limit")
        await delivery.send(
            command_message,
            "Voice message is too long. "
            f"Limit: {honeybuy.settings.max_voice_duration_seconds} seconds.",
        )
        return
    if (
        voice_message.voice.file_size is not None
        and voice_message.voice.file_size > honeybuy.settings.max_voice_file_size_bytes
    ):
        logger.info(
            "Rejecting voice message over file size limit chat_id=%s user_id=%s",
            command_message.chat.id,
            command_message.from_user.id,
        )
        record_voice_rejection("file_size_limit")
        await delivery.send(
            command_message,
            "Voice message file is too large. "
            f"Limit: {honeybuy.settings.max_voice_file_size_bytes // 1_000_000} MB.",
        )
        return
    if honeybuy.transcriber is None:
        logger.info("Rejecting voice message because OPENAI_API_KEY is missing")
        record_voice_rejection("openai_api_key_missing")
        await delivery.send(
            command_message, "OPENAI_API_KEY is not configured for voice messages."
        )
        return
    await react_to_handled_messages(
        bot=bot,
        command_message=command_message,
        source_message=voice_message,
    )

    try:
        with TemporaryDirectory() as temp_dir:
            source_path = (
                Path(temp_dir) / f"telegram_voice_{source_message_id}_{source}.ogg"
            )
            webm_path = (
                Path(temp_dir) / f"telegram_voice_{source_message_id}_{source}.webm"
            )
            await bot.download(voice_message.voice.file_id, destination=source_path)
            await honeybuy.convert_voice_to_webm(
                source_path=source_path, webm_path=webm_path
            )
            transcript = await honeybuy.transcriber.transcribe(webm_path)

        observe_voice_transcript_chars(len(transcript))
        if len(transcript) > honeybuy.settings.max_transcript_characters:
            logger.info(
                "Rejecting voice transcript over text limit chat_id=%s user_id=%s",
                command_message.chat.id,
                command_message.from_user.id,
            )
            record_voice_rejection("transcript_length_limit")
            await delivery.send(
                command_message,
                "Transcribed text is too long. "
                f"Limit: {honeybuy.settings.max_transcript_characters} characters.",
            )
            return

        if await apply_recipe_command(
            honeybuy, command_message, transcript, source="voice"
        ):
            return

        parsed = await parse_text_with_ai_fallback(honeybuy, transcript)
        if await ask_for_clarification(command_message, parsed):
            return
        handled_reply_context = await apply_reply_context_command(
            honeybuy,
            message=command_message,
            parsed=parsed,
            text=transcript,
            reply_to_message=voice_reply_context_message(
                voice_message=voice_message,
            ),
        )
        if handled_reply_context:
            await honeybuy.storage.log_event(
                chat_id=command_message.chat.id,
                user_id=command_message.from_user.id,
                telegram_message_id=source_message_id,
                input_type="voice",
                raw_text=transcript,
                ai_result_json=json.dumps(
                    {
                        "source": source,
                        "action": parsed.action.value,
                        "items": list(parsed.items),
                        "needs_confirmation": parsed.needs_confirmation,
                        "reply_context": True,
                    },
                    ensure_ascii=False,
                ),
                status="ok",
            )
            return
        if parsed.action in {ParsedAction.UNKNOWN, ParsedAction.ADD_ITEMS}:
            if parsed.action == ParsedAction.UNKNOWN:
                candidate = await parse_text_with_ai_fallback(
                    honeybuy,
                    transcript,
                    default_action=ParsedAction.ADD_ITEMS,
                )
                if await ask_for_clarification(command_message, candidate):
                    return
            else:
                candidate = parse_bare_voice_items(transcript)
            if candidate is not None and candidate.items:
                await ask_voice_items_confirmation(
                    honeybuy,
                    message=command_message,
                    voice_message=voice_message,
                    transcript=transcript,
                    items=candidate.items,
                )
                return

        if not await apply_parsed_command(
            honeybuy, command_message, parsed, transcript=transcript
        ):
            return
        await honeybuy.storage.log_event(
            chat_id=command_message.chat.id,
            user_id=command_message.from_user.id,
            telegram_message_id=source_message_id,
            input_type="voice",
            raw_text=transcript,
            ai_result_json=json.dumps(
                {
                    "source": source,
                    "action": parsed.action.value,
                    "items": list(parsed.items),
                    "needs_confirmation": parsed.needs_confirmation,
                },
                ensure_ascii=False,
            ),
            status="ok",
        )
        logger.info(
            "Processed voice message source=%s chat_id=%s user_id=%s action=%s "
            "items=%s",
            source,
            command_message.chat.id,
            command_message.from_user.id,
            parsed.action.value,
            list(parsed.items),
        )
    except Exception as error:
        logger.exception("Failed to process voice message")
        await honeybuy.storage.log_event(
            chat_id=command_message.chat.id,
            user_id=command_message.from_user.id,
            telegram_message_id=source_message_id,
            input_type="voice",
            status="error",
            error=str(error),
        )
        if "ffmpeg" in str(error):
            await delivery.send(command_message, str(error))
            return
        await delivery.send(command_message, "Could not process the voice message.")


async def apply_voice_confirmation(
    honeybuy: TelegramContext,
    *,
    callback: CallbackQuery,
    action: str,
    confirmation_id: int,
) -> None:
    row = await honeybuy.storage.get_pending_confirmation(
        confirmation_id=confirmation_id,
        chat_id=callback.message.chat.id,
    )
    if row is None:
        await delivery.ack(
            callback, "This confirmation is no longer active", show_alert=True
        )
        return
    if row["user_id"] != callback.from_user.id:
        await delivery.ack(
            callback, "Only the requester can confirm this", show_alert=True
        )
        return

    try:
        items = json.loads(row["items_json"])
    except json.JSONDecodeError:
        items = None
    if (
        not isinstance(items, list)
        or not items
        or not all(isinstance(item, str) and item.strip() for item in items)
    ):
        await delivery.ack(callback, "Invalid voice confirmation", show_alert=True)
        return

    if action == "cancel":
        resolved = await honeybuy.storage.resolve_pending_confirmation(
            confirmation_id=confirmation_id,
            chat_id=callback.message.chat.id,
            status="cancelled",
        )
        if not resolved:
            await delivery.ack(
                callback, "This confirmation is no longer active", show_alert=True
            )
            return
        await delivery.ack(callback, "Cancelled")
        await delivery.edit(callback.message, "Cancelled.")
        return

    if action == "add":
        resolved = await honeybuy.storage.resolve_pending_confirmation(
            confirmation_id=confirmation_id,
            chat_id=callback.message.chat.id,
            status="confirmed_add",
        )
        if not resolved:
            await delivery.ack(
                callback, "This confirmation is no longer active", show_alert=True
            )
            return
        added = [
            await honeybuy.service.add_item(
                chat_id=callback.message.chat.id,
                name=item,
                user_id=callback.from_user.id,
            )
            for item in items
        ]
        await delivery.ack(callback, "Added")
        await answer_item_result(
            honeybuy,
            message=callback.message,
            title="Added",
            kind="added",
            action="add",
            source="voice_confirmation",
            items=added,
            edit=True,
        )
        return

    if action == "bought":
        ids = await honeybuy.service.resolve_active_item_ids(
            chat_id=callback.message.chat.id, names=items
        )
        if not ids:
            await delivery.ack(callback, EXACT_NAME_HINT, show_alert=True)
            return
        resolved = await honeybuy.storage.resolve_pending_confirmation(
            confirmation_id=confirmation_id,
            chat_id=callback.message.chat.id,
            status="confirmed_bought",
        )
        if not resolved:
            await delivery.ack(
                callback, "This confirmation is no longer active", show_alert=True
            )
            return
        bought = await honeybuy.service.update_items_by_id(
            chat_id=callback.message.chat.id, item_ids=ids, action="bought"
        )
        await delivery.ack(callback, "Marked bought")
        await answer_item_result(
            honeybuy,
            message=callback.message,
            title="Marked bought",
            kind="bought",
            action="bought",
            source="voice_confirmation",
            items=bought,
            edit=True,
        )
        return

    await delivery.ack(callback, "Unknown action", show_alert=True)


async def voice_message(message: Message, honeybuy: TelegramContext, bot: Bot) -> None:
    await process_voice_source(
        honeybuy,
        command_message=message,
        voice_message=message,
        bot=bot,
        source="direct",
    )


async def voice_confirm_callback(
    callback: CallbackQuery,
    honeybuy: TelegramContext,
    callback_data: callbacks.VoiceConfirm,
) -> None:
    await apply_voice_confirmation(
        honeybuy,
        callback=callback,
        action=callback_data.action,
        confirmation_id=callback_data.confirmation_id,
    )


def build_router() -> Router:
    router = Router(name="voice")
    router.message.register(voice_message, F.voice)
    router.callback_query.register(
        voice_confirm_callback, callbacks.VoiceConfirm.filter()
    )
    return router
