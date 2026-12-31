"""Best-effort Telegram output. Retries never include handler or domain work."""

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.methods import EditMessageText, SetMessageReaction, TelegramMethod
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultUnion,
    Message,
    ReactionTypeEmoji,
)

from honeybuy_tg.telegram.pages import text_pages

logger = logging.getLogger(__name__)
MAX_RETRY_AFTER = 2


async def _request[T](method: TelegramMethod[T]) -> T:
    """Try once more on a short flood wait or an idempotent network failure."""
    try:
        return await method
    except TelegramRetryAfter as error:
        if not 0 <= error.retry_after <= MAX_RETRY_AFTER:
            raise
        await asyncio.sleep(error.retry_after)
    except TelegramNetworkError:
        # A timed-out send may already have created a message.
        if not isinstance(method, (EditMessageText, SetMessageReaction)):
            raise
    return await method


def _log_failure(method: TelegramMethod, error: TelegramAPIError | ClientDecodeError) -> None:
    # Decode errors include the raw response, which can contain private data.
    logger.warning(
        "Telegram %s failed (%s)", type(method).__name__, type(error).__name__
    )


async def _deliver[T](method: TelegramMethod[T]) -> T | None:
    try:
        return await _request(method)
    except (TelegramAPIError, ClientDecodeError) as error:
        _log_failure(method, error)
        return None


async def _edit(
    method: EditMessageText, *, fallback: Message | None = None
) -> Message | bool | None:
    try:
        return await _request(method)
    except (TelegramAPIError, ClientDecodeError) as error:
        if isinstance(error, (TelegramBadRequest, TelegramNotFound)):
            reason = error.message.casefold()
            if "message is not modified" in reason:
                return True
            if fallback is not None and (
                "message can't be edited" in reason
                or "message to edit not found" in reason
            ):
                return await send(
                    fallback, method.text, reply_markup=method.reply_markup
                )
        _log_failure(method, error)
        return None


async def send(
    message: Message,
    text: str,
    *,
    parse_mode: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message | None:
    # HTML is rendered in complete pages before reaching delivery.
    parts = [text] if parse_mode else list(text_pages(text))
    sent = None
    for index, part in enumerate(parts):
        sent = await _deliver(
            message.answer(
                part,
                parse_mode=parse_mode,
                reply_markup=reply_markup if index == len(parts) - 1 else None,
            )
        )
        if sent is None:
            break
    return sent


async def edit(
    message: Message,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message | None:
    """Return the actual message to track, including a same-topic replacement."""
    parts = list(text_pages(text))
    if not parts:
        return None
    result = await _edit(
        message.edit_text(parts[0], reply_markup=reply_markup if len(parts) == 1 else None),
        fallback=message,
    )
    if not result:
        return None
    for index, part in enumerate(parts[1:], start=1):
        markup = reply_markup if index == len(parts) - 1 else None
        if await send(message, part, reply_markup=markup) is None:
            break
    return result if isinstance(result, Message) else message


async def ack(
    callback: CallbackQuery, text: str | None = None, *, show_alert: bool = False
) -> bool:
    return bool(
        await _deliver(callback.answer(text and text[:200], show_alert=show_alert))
    )


async def edit_inline(bot: Bot, inline_message_id: str, text: str) -> None:
    await _edit(
        EditMessageText(
            text=text, inline_message_id=inline_message_id, parse_mode=None
        ).as_(bot)
    )


async def answer_inline(
    query: InlineQuery, results: list[InlineQueryResultUnion]
) -> None:
    await _deliver(query.answer(results, is_personal=True, cache_time=0))


async def react(bot: Bot, chat_id: int, message_id: int, emoji: str) -> None:
    await _deliver(
        SetMessageReaction(
            chat_id=chat_id,
            message_id=message_id,
            reaction=[ReactionTypeEmoji(emoji=emoji)],
        ).as_(bot)
    )
