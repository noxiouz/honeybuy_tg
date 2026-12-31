import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from honeybuy_tg.ai import RecipeExtractor
from honeybuy_tg.formatting import (
    format_recipe_list,
    format_recipe_saved,
)
from honeybuy_tg.models import Recipe
from honeybuy_tg.recipes import (
    AddRecipeRequest,
    LearnRecipeRequest,
    looks_like_pasted_recipe_text,
    parse_add_recipe_request,
    parse_learn_recipe_request,
    parse_recipe_alias_argument,
    parse_recipe_alias_request,
    recipe_command_from_ai,
    should_try_ai_recipe_command,
)
from honeybuy_tg.storage import (
    RecipeAliasConflictError,
    RecipeAlreadyExistsError,
    StaleRecipeOverwriteError,
    normalize_item_name,
    recipe_state_digest,
)
from honeybuy_tg.telegram import callbacks, delivery
from honeybuy_tg.telegram.access import require_allowed, require_allowed_callback
from honeybuy_tg.telegram.commands import command_argument
from honeybuy_tg.telegram.context import TelegramContext
from honeybuy_tg.telegram.shopping import answer_item_result

logger = logging.getLogger("honeybuy_tg.telegram_bot")


@dataclass(frozen=True)
class ExtractedRecipeSave:
    name: str
    source_url: str | None
    ingredients: list[tuple[str, str | None]]


def recipe_overwrite_target_payload(recipe: Recipe) -> dict[str, object]:
    return {
        "id": recipe.id,
        "normalized_name": recipe.normalized_name,
        "state_digest": recipe_state_digest(recipe),
    }


def recipe_name_from_ai(payload: dict[str, object], *, fallback: str) -> str:
    name = payload.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return fallback


def recipe_ingredients_from_ai(
    payload: dict[str, object],
) -> list[tuple[str, str | None]]:
    raw_ingredients = payload.get("ingredients", [])
    if not isinstance(raw_ingredients, list):
        return []

    ingredients = []
    for raw_ingredient in raw_ingredients:
        if not isinstance(raw_ingredient, dict):
            continue
        name = raw_ingredient.get("name")
        quantity = raw_ingredient.get("quantity")
        if not isinstance(name, str) or not name.strip():
            continue
        ingredients.append(
            (
                name.strip(),
                quantity.strip()
                if isinstance(quantity, str) and quantity.strip()
                else None,
            )
        )
    return ingredients


async def extract_recipe_save_from_request(
    *,
    learn_request: LearnRecipeRequest,
    recipe_extractor: RecipeExtractor,
    fetch_page: Callable[[str], Awaitable[str]],
) -> ExtractedRecipeSave:
    if learn_request.recipe_text is not None:
        page_text = learn_request.recipe_text
        source_url = None
    elif learn_request.url is not None:
        page_text = await fetch_page(learn_request.url)
        source_url = learn_request.url
    else:
        raise ValueError("Recipe learning needs a URL or pasted text")

    payload = await recipe_extractor.extract(
        requested_name=learn_request.name,
        source_url=source_url,
        page_text=page_text,
    )
    return ExtractedRecipeSave(
        name=recipe_name_from_ai(payload, fallback=learn_request.name),
        source_url=source_url,
        ingredients=recipe_ingredients_from_ai(payload),
    )


def recipe_overwrite_keyboard(confirmation_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Replace recipe",
                    callback_data=callbacks.RecipeOverwrite(
                        action="confirm", confirmation_id=confirmation_id
                    ).pack(),
                ),
                InlineKeyboardButton(
                    text="Cancel",
                    callback_data=callbacks.RecipeOverwrite(
                        action="cancel", confirmation_id=confirmation_id
                    ).pack(),
                ),
            ]
        ]
    )


async def ask_recipe_overwrite_confirmation(
    honeybuy: TelegramContext,
    *,
    message: Message,
    existing_recipe: Recipe,
    extracted_recipe: ExtractedRecipeSave,
) -> None:
    if message.from_user is None:
        return
    confirmation_id = await honeybuy.storage.create_pending_confirmation(
        chat_id=message.chat.id,
        user_id=message.from_user.id,
        source_message_id=message.message_id,
        items_json=json.dumps(
            {
                "type": "recipe_overwrite",
                "name": extracted_recipe.name,
                "source_url": extracted_recipe.source_url,
                "ingredients": extracted_recipe.ingredients,
                "target_recipe": recipe_overwrite_target_payload(existing_recipe),
            },
            ensure_ascii=False,
        ),
    )
    await delivery.send(
        message,
        f"Recipe already exists: {existing_recipe.name}\n"
        f"Replace it with {extracted_recipe.name}?",
        reply_markup=recipe_overwrite_keyboard(confirmation_id),
    )


async def apply_recipe_command(
    honeybuy: TelegramContext, message: Message, text: str, *, source: str
) -> bool:
    if message.from_user is None:
        return False

    learn_request = parse_learn_recipe_request(text)
    add_request = parse_add_recipe_request(text)
    alias_request = parse_recipe_alias_request(text)
    if (
        learn_request is None
        and add_request is None
        and alias_request is None
        and honeybuy.recipe_command_parser is not None
        and should_try_ai_recipe_command(text)
    ):
        try:
            recipe_command = recipe_command_from_ai(
                await honeybuy.recipe_command_parser.parse(text)
            )
        except Exception:
            logger.exception("Failed to parse recipe command with AI")
        else:
            if (
                recipe_command.action == "learn_recipe"
                and recipe_command.name is not None
            ):
                recipe_text = (
                    text
                    if looks_like_pasted_recipe_text(text)
                    else recipe_command.recipe_text
                )
                learn_request = LearnRecipeRequest(
                    name=recipe_command.name,
                    url=None if recipe_text is not None else recipe_command.url,
                    recipe_text=recipe_text,
                )
            elif (
                recipe_command.action == "add_recipe"
                and recipe_command.name is not None
            ):
                add_request = AddRecipeRequest(name=recipe_command.name)

    if alias_request is not None:
        try:
            recipe = await honeybuy.service.add_recipe_alias(
                chat_id=message.chat.id,
                recipe_name=alias_request.recipe_name,
                alias=alias_request.alias,
                user_id=message.from_user.id,
            )
        except RecipeAliasConflictError as error:
            await delivery.send(
                message, f"Alias already points to recipe: {error.recipe.name}"
            )
            return True
        except ValueError:
            await delivery.send(message, "Usage: /recipe_alias pancakes = breakfast")
            return True
        if recipe is None:
            await delivery.send(
                message, f"I do not know recipe: {alias_request.recipe_name}"
            )
            return True
        await delivery.send(
            message, f"Saved alias for {recipe.name}: {alias_request.alias}"
        )
        return True

    if learn_request is not None:
        if honeybuy.recipe_extractor is None:
            await delivery.send(
                message,
                "Recipe learning needs OPENAI_API_KEY because the recipe must be "
                "converted into ingredients.",
            )
            return True

        try:
            extracted_recipe = await extract_recipe_save_from_request(
                learn_request=learn_request,
                recipe_extractor=honeybuy.recipe_extractor,
                fetch_page=honeybuy.fetch_recipe_page_text,
            )
            recipe = await honeybuy.service.save_recipe(
                chat_id=message.chat.id,
                name=extracted_recipe.name,
                source_url=extracted_recipe.source_url,
                user_id=message.from_user.id,
                ingredients=extracted_recipe.ingredients,
            )
        except RecipeAlreadyExistsError as error:
            await ask_recipe_overwrite_confirmation(
                honeybuy,
                message=message,
                existing_recipe=error.recipe,
                extracted_recipe=extracted_recipe,
            )
            return True
        except RecipeAliasConflictError as error:
            await delivery.send(
                message,
                f"Recipe name conflicts with alias: {error.alias}\n"
                f"Alias already points to recipe: {error.recipe.name}",
            )
            return True
        except Exception as error:
            logger.exception("Failed to learn recipe")
            await honeybuy.storage.log_event(
                chat_id=message.chat.id,
                user_id=message.from_user.id,
                telegram_message_id=message.message_id,
                input_type="recipe",
                raw_text=text,
                status="error",
                error=str(error),
            )
            await delivery.send(
                message,
                "I could not learn that recipe.\n\n"
                "Try a public recipe link, or paste the recipe text.",
            )
            return True

        await honeybuy.storage.log_event(
            chat_id=message.chat.id,
            user_id=message.from_user.id,
            telegram_message_id=message.message_id,
            input_type="recipe",
            raw_text=text,
            ai_result_json=json.dumps(
                {
                    "source": source,
                    "recipe": recipe.name,
                    "ingredients": len(recipe.ingredients),
                },
                ensure_ascii=False,
            ),
            status="ok",
        )
        await delivery.send(message, format_recipe_saved(recipe))
        return True

    if add_request is None:
        return False

    recipe = await honeybuy.service.get_recipe(
        chat_id=message.chat.id, name=add_request.name
    )
    if recipe is None:
        await delivery.send(
            message,
            f"I do not know recipe: {add_request.name}\n\n"
            "Teach it first: выучи солянка https://... or paste the recipe text.",
        )
        return True

    added = await honeybuy.service.add_recipe_ingredients(
        chat_id=message.chat.id,
        recipe=recipe,
        user_id=message.from_user.id,
    )
    await answer_item_result(
        honeybuy,
        message=message,
        title=f"Added ingredients for {recipe.name}",
        empty_text=f"Everything for {recipe.name} is already on the list.",
        kind="added",
        action="add",
        source="recipe",
        items=added,
    )
    return True


async def apply_recipe_overwrite_confirmation(
    honeybuy: TelegramContext,
    *,
    callback: CallbackQuery,
    action: str,
    confirmation_id: int,
) -> None:
    if not await require_allowed_callback(honeybuy, callback):
        return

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
        payload = json.loads(row["items_json"])
    except json.JSONDecodeError:
        await delivery.ack(callback, "Invalid recipe confirmation", show_alert=True)
        return
    if not isinstance(payload, dict) or payload.get("type") != "recipe_overwrite":
        await delivery.ack(callback, "Unknown confirmation", show_alert=True)
        return

    if action == "cancel":
        claimed = await honeybuy.storage.claim_pending_confirmation(
            confirmation_id=confirmation_id,
            chat_id=callback.message.chat.id,
            user_id=callback.from_user.id,
            status="cancelled_recipe_overwrite",
        )
        if claimed is None:
            await delivery.ack(
                callback, "This confirmation is no longer active", show_alert=True
            )
            return
        await delivery.ack(callback, "Cancelled")
        await delivery.edit(callback.message, "Recipe replacement cancelled.")
        return

    if action != "confirm":
        await delivery.ack(callback, "Unknown action", show_alert=True)
        return

    name = payload.get("name")
    source_url = payload.get("source_url")
    raw_ingredients = payload.get("ingredients")
    target_recipe = payload.get("target_recipe")
    if (
        not isinstance(name, str)
        or not isinstance(raw_ingredients, list)
        or not isinstance(target_recipe, dict)
    ):
        await delivery.ack(callback, "Invalid recipe confirmation", show_alert=True)
        return
    if source_url is not None and not isinstance(source_url, str):
        await delivery.ack(callback, "Invalid recipe confirmation", show_alert=True)
        return
    target_id = target_recipe.get("id")
    target_normalized_name = target_recipe.get("normalized_name")
    target_state_digest = target_recipe.get("state_digest")
    if (
        not isinstance(target_id, int)
        or not isinstance(target_normalized_name, str)
        or not isinstance(target_state_digest, str)
        or normalize_item_name(name) != target_normalized_name
    ):
        await delivery.ack(callback, "Invalid recipe confirmation", show_alert=True)
        return

    ingredients: list[tuple[str, str | None]] = []
    for raw_ingredient in raw_ingredients:
        if not isinstance(raw_ingredient, list) or len(raw_ingredient) != 2:
            await delivery.ack(callback, "Invalid recipe confirmation", show_alert=True)
            return
        ingredient_name, quantity = raw_ingredient
        if not isinstance(ingredient_name, str):
            await delivery.ack(callback, "Invalid recipe confirmation", show_alert=True)
            return
        if quantity is not None and not isinstance(quantity, str):
            await delivery.ack(callback, "Invalid recipe confirmation", show_alert=True)
            return
        ingredients.append((ingredient_name, quantity))

    claimed = await honeybuy.storage.claim_pending_confirmation(
        confirmation_id=confirmation_id,
        chat_id=callback.message.chat.id,
        user_id=callback.from_user.id,
        status="claiming_recipe_overwrite",
    )
    if claimed is None:
        await delivery.ack(
            callback, "This confirmation is no longer active", show_alert=True
        )
        return

    async def mark_stale_recipe_overwrite(
        *,
        message_text: str,
        callback_text: str,
    ) -> None:
        updated = await honeybuy.storage.update_confirmation_status(
            confirmation_id=confirmation_id,
            chat_id=callback.message.chat.id,
            current_status="claiming_recipe_overwrite",
            status="stale_recipe_overwrite",
        )
        if not updated:
            await delivery.ack(
                callback, "This confirmation is no longer active", show_alert=True
            )
            return
        await delivery.ack(callback, callback_text, show_alert=True)
        await delivery.edit(callback.message, message_text)

    try:
        recipe = await honeybuy.service.save_recipe(
            chat_id=callback.message.chat.id,
            name=name,
            source_url=source_url,
            user_id=callback.from_user.id,
            ingredients=ingredients,
            overwrite=True,
            expected_recipe_id=target_id,
            expected_normalized_name=target_normalized_name,
            expected_state_digest=target_state_digest,
        )
    except StaleRecipeOverwriteError:
        await mark_stale_recipe_overwrite(
            message_text=(
                "Recipe replacement expired because the saved recipe changed. "
                "Learn it again to replace the current recipe."
            ),
            callback_text="Recipe changed; learn it again",
        )
        return
    except RecipeAliasConflictError as error:
        await mark_stale_recipe_overwrite(
            message_text=(
                "Recipe replacement expired because the name now matches "
                f"alias: {error.alias}\n"
                f"Alias already points to recipe: {error.recipe.name}\n"
                "Learn it again to replace the current recipe."
            ),
            callback_text="Recipe name now points to another recipe",
        )
        return

    resolved = await honeybuy.storage.update_confirmation_status(
        confirmation_id=confirmation_id,
        chat_id=callback.message.chat.id,
        current_status="claiming_recipe_overwrite",
        status="confirmed_recipe_overwrite",
    )
    if not resolved:
        await delivery.ack(
            callback, "This confirmation is no longer active", show_alert=True
        )
        return
    await delivery.ack(callback, "Replaced")
    await delivery.edit(callback.message, format_recipe_saved(recipe))


async def recipes(message: Message, honeybuy: TelegramContext) -> None:
    if not await require_allowed(honeybuy, message):
        return
    await delivery.send(
        message,
        format_recipe_list(
            await honeybuy.service.list_recipes(chat_id=message.chat.id)
        ),
    )


async def recipe_alias(message: Message, honeybuy: TelegramContext) -> None:
    if message.from_user is None or not await require_allowed(honeybuy, message):
        return
    alias_request = parse_recipe_alias_argument(
        command_argument(message.text, "/recipe_alias")
    )
    if alias_request is None:
        await delivery.send(message, "Usage: /recipe_alias pancakes = breakfast")
        return
    try:
        recipe = await honeybuy.service.add_recipe_alias(
            chat_id=message.chat.id,
            recipe_name=alias_request.recipe_name,
            alias=alias_request.alias,
            user_id=message.from_user.id,
        )
    except RecipeAliasConflictError as error:
        await delivery.send(
            message, f"Alias already points to recipe: {error.recipe.name}"
        )
        return
    except ValueError:
        await delivery.send(message, "Usage: /recipe_alias pancakes = breakfast")
        return
    if recipe is None:
        await delivery.send(
            message, f"I do not know recipe: {alias_request.recipe_name}"
        )
        return
    await delivery.send(
        message, f"Saved alias for {recipe.name}: {alias_request.alias}"
    )


async def delete_recipe(message: Message, honeybuy: TelegramContext) -> None:
    if not await require_allowed(honeybuy, message):
        return
    name = command_argument(message.text, "/delete_recipe")
    if not name:
        await delivery.send(message, "Usage: /delete_recipe solyanka")
        return
    recipe = await honeybuy.service.delete_recipe(chat_id=message.chat.id, name=name)
    if recipe is None:
        await delivery.send(message, f"I do not know recipe: {name}")
        return
    await delivery.send(message, f"Deleted recipe: {recipe.name}")


async def recipe_overwrite_callback(
    callback: CallbackQuery,
    honeybuy: TelegramContext,
    callback_data: callbacks.RecipeOverwrite,
) -> None:
    await apply_recipe_overwrite_confirmation(
        honeybuy,
        callback=callback,
        action=callback_data.action,
        confirmation_id=callback_data.confirmation_id,
    )


def build_router() -> Router:
    router = Router(name="recipes")
    router.message.register(recipes, Command("recipes"))
    router.message.register(recipe_alias, Command("recipe_alias"))
    router.message.register(delete_recipe, Command("delete_recipe"))
    router.callback_query.register(
        recipe_overwrite_callback, callbacks.RecipeOverwrite.filter()
    )
    return router
