"""Wire formats shared by Telegram keyboards and callback filters."""

import re
from typing import Annotated, Literal

from aiogram.filters.callback_data import CallbackData
from pydantic import BeforeValidator, Field


def _parse_id(value: object) -> object:
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value):
        return int(value)
    return value


CallbackId = Annotated[
    int, Field(strict=True, gt=0, le=2**63 - 1), BeforeValidator(_parse_id)
]


class Bought(CallbackData, prefix="bought"):
    item_id: CallbackId


class Remove(CallbackData, prefix="remove"):
    item_id: CallbackId


class ShopBought(CallbackData, prefix="shop_bought"):
    item_id: CallbackId


class VoiceConfirm(CallbackData, prefix="voice_confirm"):
    action: Literal["add", "bought", "cancel"]
    confirmation_id: CallbackId


class RecipeOverwrite(CallbackData, prefix="recipe_overwrite"):
    action: Literal["confirm", "cancel"]
    confirmation_id: CallbackId


class TextParseMode(CallbackData, prefix="text_parse_mode"):
    mode: Literal["off", "mention", "all"]


class ClearList(CallbackData, prefix="clear_list"):
    action: Literal["confirm", "cancel"]


class InlineCapture(CallbackData, prefix="inline_capture"):
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{20,48}$")


KNOWN_PREFIXES = frozenset(
    callback.__prefix__
    for callback in (
        Bought,
        Remove,
        ShopBought,
        VoiceConfirm,
        RecipeOverwrite,
        TextParseMode,
        ClearList,
        InlineCapture,
    )
)
