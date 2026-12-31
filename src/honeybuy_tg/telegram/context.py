"""Per-dispatcher dependencies supplied to handlers by aiogram workflow data."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from honeybuy_tg.ai import (
    RecipeCommandParser,
    RecipeExtractor,
    ShoppingItemCategorizer,
    ShoppingTextParser,
    VoiceTranscriber,
)
from honeybuy_tg.config import Settings
from honeybuy_tg.service import ShoppingListService
from honeybuy_tg.storage import Storage
from honeybuy_tg.telegram.isolation import ChatIsolation


class VoiceConverter(Protocol):
    async def __call__(self, *, source_path: Path, webm_path: Path) -> None: ...


@dataclass(frozen=True)
class TelegramContext:
    settings: Settings
    storage: Storage
    service: ShoppingListService
    isolation: ChatIsolation
    transcriber: VoiceTranscriber | None
    categorizer: ShoppingItemCategorizer | None
    text_parser: ShoppingTextParser | None
    recipe_extractor: RecipeExtractor | None
    recipe_command_parser: RecipeCommandParser | None
    now: Callable[[], datetime]
    convert_voice_to_webm: VoiceConverter
    fetch_recipe_page_text: Callable[[str], Awaitable[str]]
