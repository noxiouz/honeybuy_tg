import asyncio
import logging
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    Message,
    TelegramObject,
)

from honeybuy_tg.ai import (
    RecipeCommandParser,
    RecipeExtractor,
    ShoppingItemCategorizer,
    ShoppingItemNormalizer,
    ShoppingTextParser,
    VoiceTranscriber,
)
from honeybuy_tg.config import Settings
from honeybuy_tg.metrics import (
    record_bot_start,
    record_message,
)
from honeybuy_tg.models import Recipe
from honeybuy_tg.recipes import (
    LearnRecipeRequest,
    fetch_recipe_page_text,
)
from honeybuy_tg.service import ShoppingListService
from honeybuy_tg.storage import Storage
from honeybuy_tg.telegram import (
    access,
    callbacks,
    commands,
    inline,
    input,
    recipes,
    shopping,
    voice,
)
from honeybuy_tg.telegram.context import TelegramContext
from honeybuy_tg.telegram.isolation import ChatIsolation

logger = logging.getLogger(__name__)

# Preserve the public helper imports used by callers of telegram_bot.
is_allowed_user = access.is_allowed_user
is_owner_user = access.is_owner_user
command_argument = commands.command_argument
help_text = commands.help_text
get_effective_text_parse_mode = input.get_effective_text_parse_mode
is_explicit_voice_reanalysis_command = input.is_explicit_voice_reanalysis_command
is_voice_reanalysis_request = input.is_voice_reanalysis_request
should_parse_text_message = input.should_parse_text_message
strip_bot_mention = input.strip_bot_mention
text_parse_mode_text = input.text_parse_mode_text
ExtractedRecipeSave = recipes.ExtractedRecipeSave
recipe_ingredients_from_ai = recipes.recipe_ingredients_from_ai
recipe_name_from_ai = recipes.recipe_name_from_ai
recipe_overwrite_target_payload = recipes.recipe_overwrite_target_payload
build_shop_keyboard = shopping.build_shop_keyboard
build_shop_session_keyboard = shopping.build_shop_session_keyboard
is_context_item_reference = shopping.is_context_item_reference
is_last_added_reference = shopping.is_last_added_reference
is_undo_added_request = shopping.is_undo_added_request
parse_item_ids = shopping.parse_item_ids
VoiceSourceMessage = voice.VoiceSourceMessage
has_reply_context = voice.has_reply_context
parse_bare_voice_items = voice.parse_bare_voice_items
parse_text_command_with_ai_fallback = voice.parse_text_command_with_ai_fallback
reply_text_parse_source_message = voice.reply_text_parse_source_message
source_message_text = voice.source_message_text
voice_message_id = voice.voice_message_id
voice_reanalysis_source_message = voice.voice_reanalysis_source_message
voice_reply_context_message = voice.voice_reply_context_message


class MetricsMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        kind = telegram_event_kind(event)
        try:
            result = await handler(event, data)
        except Exception:
            record_message(kind=kind, status="error")
            raise
        record_message(kind=kind, status="ok")
        return result


def telegram_event_kind(event: TelegramObject) -> str:
    if isinstance(event, CallbackQuery):
        prefix = (event.data or "").partition(":")[0]
        if prefix in callbacks.KNOWN_PREFIXES:
            return f"callback:{prefix}"
        return "callback"
    if isinstance(event, Message):
        if event.voice:
            return "voice"
        if event.photo:
            return "photo"
        if event.text:
            return "text"
        return "message"
    return event.__class__.__name__.casefold()


def build_dispatcher(settings: Settings, storage: Storage) -> Dispatcher:
    transcriber = (
        VoiceTranscriber(
            api_key=settings.openai_api_key,
            model=settings.openai_transcribe_model,
        )
        if settings.openai_api_key
        else None
    )
    categorizer = (
        ShoppingItemCategorizer(
            api_key=settings.openai_api_key,
            model=settings.openai_parse_model,
        )
        if settings.openai_api_key
        else None
    )
    text_parser = (
        ShoppingTextParser(
            api_key=settings.openai_api_key,
            model=settings.openai_parse_model,
        )
        if settings.openai_api_key
        else None
    )
    recipe_extractor = (
        RecipeExtractor(
            api_key=settings.openai_api_key,
            model=settings.openai_parse_model,
        )
        if settings.openai_api_key
        else None
    )
    recipe_command_parser = (
        RecipeCommandParser(
            api_key=settings.openai_api_key,
            model=settings.openai_parse_model,
        )
        if settings.openai_api_key
        else None
    )
    item_normalizer = (
        ShoppingItemNormalizer(
            api_key=settings.openai_api_key,
            model=settings.openai_parse_model,
        )
        if settings.openai_api_key
        else None
    )
    service = ShoppingListService(
        storage,
        item_normalizer=item_normalizer,
        normalization_cache_ttl_seconds=settings.item_normalization_cache_ttl_seconds,
    )
    if transcriber is not None and not is_ffmpeg_available():
        logger.warning(
            "OPENAI_API_KEY is configured, but ffmpeg is missing; "
            "voice messages will not work until ffmpeg is installed"
        )
    isolation = ChatIsolation()

    honeybuy = TelegramContext(
        settings=settings,
        storage=storage,
        service=service,
        isolation=isolation,
        transcriber=transcriber,
        categorizer=categorizer,
        text_parser=text_parser,
        recipe_extractor=recipe_extractor,
        recipe_command_parser=recipe_command_parser,
        now=lambda: datetime.now(UTC),
        convert_voice_to_webm=convert_voice_to_webm,
        fetch_recipe_page_text=fetch_recipe_page_text,
    )
    dispatcher = Dispatcher(honeybuy=honeybuy)
    dispatcher.update.outer_middleware(isolation)
    dispatcher.message.middleware(MetricsMiddleware())
    dispatcher.callback_query.middleware(MetricsMiddleware())
    dispatcher.message.middleware(input.prepare_text)
    dispatcher.message.middleware(access.AccessMiddleware())
    dispatcher.callback_query.middleware(access.AccessMiddleware())
    dispatcher.include_routers(
        inline.build_router(),
        commands.build_router(),
        shopping.build_router(),
        recipes.build_router(),
        input.build_settings_router(),
        voice.build_router(),
        input.build_router(),
    )
    return dispatcher


async def learn_recipe_from_request(
    *,
    learn_request: LearnRecipeRequest,
    recipe_extractor: RecipeExtractor,
    service: ShoppingListService,
    chat_id: int,
    user_id: int,
    overwrite: bool = False,
) -> Recipe:
    extracted_recipe = await extract_recipe_save_from_request(
        learn_request=learn_request,
        recipe_extractor=recipe_extractor,
    )
    return await service.save_recipe(
        chat_id=chat_id,
        name=extracted_recipe.name,
        source_url=extracted_recipe.source_url,
        user_id=user_id,
        ingredients=extracted_recipe.ingredients,
        overwrite=overwrite,
    )


async def extract_recipe_save_from_request(
    *,
    learn_request: LearnRecipeRequest,
    recipe_extractor: RecipeExtractor,
) -> ExtractedRecipeSave:
    return await recipes.extract_recipe_save_from_request(
        learn_request=learn_request,
        recipe_extractor=recipe_extractor,
        fetch_page=fetch_recipe_page_text,
    )


async def run_bot(settings: Settings, storage: Storage) -> None:
    await storage.init()
    bot = Bot(token=settings.telegram_bot_token)
    await set_bot_commands(bot)
    dispatcher = build_dispatcher(settings, storage)
    record_bot_start()
    logger.info(
        "Starting Telegram polling; voice_duration_limit=%ss voice_file_size_limit=%s",
        settings.max_voice_duration_seconds,
        settings.max_voice_file_size_bytes,
    )
    await dispatcher.start_polling(bot)


async def set_bot_commands(bot: Bot) -> None:
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Start bot"),
            BotCommand(command="help", description="Show help"),
            BotCommand(command="whoami", description="Show user and chat IDs"),
            BotCommand(command="authorize", description="Authorize this chat"),
            BotCommand(command="list", description="Show shopping list"),
            BotCommand(command="shop", description="Shopping checklist mode"),
            BotCommand(command="add", description="Add item, e.g. /add milk"),
            BotCommand(command="remove", description="Remove item, e.g. /remove milk"),
            BotCommand(command="bought", description="Mark item bought"),
            BotCommand(command="clear_bought", description="Clear bought items"),
            BotCommand(command="clear", description="Clear active list"),
            BotCommand(command="recipes", description="Show saved recipes"),
            BotCommand(command="recipe_alias", description="Add a recipe alias"),
            BotCommand(command="delete_recipe", description="Delete a saved recipe"),
            BotCommand(command="reanalyze", description="Reanalyze replied voice"),
            BotCommand(command="text_parse_mode", description="Set text parsing mode"),
        ]
    )


async def convert_voice_to_webm(*, source_path: Path, webm_path: Path) -> None:
    if not is_ffmpeg_available():
        raise RuntimeError("ffmpeg is required to process Telegram voice messages")

    async with ffmpeg_process(source_path=source_path, webm_path=webm_path) as process:
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
        except TimeoutError as error:
            raise RuntimeError(
                "ffmpeg timed out while converting voice message"
            ) from error

    if process.returncode != 0:
        raise RuntimeError(
            "ffmpeg failed to convert Telegram voice message: "
            f"{stderr.decode(errors='replace').strip()}"
        )


@asynccontextmanager
async def ffmpeg_process(
    *,
    source_path: Path,
    webm_path: Path,
) -> AsyncIterator[asyncio.subprocess.Process]:
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source_path),
        "-vn",
        "-c:a",
        "libopus",
        "-f",
        "webm",
        str(webm_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        yield process
    finally:
        await kill_process(process)


async def kill_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return

    process.kill()
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except TimeoutError:
        logger.warning("Timed out waiting for killed process %s", process.pid)


def is_ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None
