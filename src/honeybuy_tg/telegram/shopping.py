import logging

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from honeybuy_tg.formatting import (
    ShopSessionItem,
    format_item,
    format_updated,
    group_items_by_category,
    group_shop_session_items,
    has_shop_categories,
)
from honeybuy_tg.metrics import record_shopping_action
from honeybuy_tg.models import ShoppingItem
from honeybuy_tg.parser import (
    ParsedAction,
    ParsedCommand,
    normalize_text,
)
from honeybuy_tg.storage import normalize_item_name
from honeybuy_tg.telegram import callbacks, delivery, pages
from honeybuy_tg.telegram.access import (
    is_owner_user,
    require_allowed,
    require_allowed_callback,
)
from honeybuy_tg.telegram.commands import command_argument
from honeybuy_tg.telegram.context import TelegramContext

logger = logging.getLogger("honeybuy_tg.telegram_bot")

LAST_ADDED_REFERENCE = "__last_added__"


CONTEXT_ITEM_REFERENCES = {
    "это",
    "этот",
    "эту",
    "эти",
    "this",
    "that",
    "it",
}

UNDO_ADDED_REQUESTS = {
    "отмени",
    "отмена",
    "отмени последнее",
    "отмени предыдущее",
    "отмени предыдущие",
    "отмени добавленное",
    "удали последнее",
    "удали предыдущее",
    "удали предыдущие",
    "удали добавленное",
    "убери последнее",
    "убери предыдущее",
    "убери предыдущие",
    "убери добавленное",
    "последнее убери",
    "предыдущее убери",
    "не надо",
    "не нужно",
    "undo",
    "undo last",
}


def is_context_item_reference(items: tuple[str, ...]) -> bool:
    return bool(items) and all(
        normalize_text(item) in CONTEXT_ITEM_REFERENCES for item in items
    )


def is_last_added_reference(items: tuple[str, ...]) -> bool:
    return items == (LAST_ADDED_REFERENCE,)


def is_undo_added_request(text: str) -> bool:
    normalized = normalize_text(text)
    if normalized in UNDO_ADDED_REQUESTS:
        return True
    if normalized.endswith(" не надо") or normalized.endswith(" не нужно"):
        return True
    return any(
        phrase in normalized
        for phrase in (
            "что было добавлено",
            "что добавил",
            "что добавили",
            "то что добавил",
            "то что добавили",
            "которое добавил",
            "которое добавили",
        )
    ) and (
        normalized.startswith("удали")
        or normalized.startswith("убери")
        or normalized.startswith("отмени")
    )


def parse_item_ids(raw_item_ids: str | None) -> tuple[int, ...]:
    if not raw_item_ids:
        return ()
    item_ids = []
    for raw_item_id in raw_item_ids.split(","):
        raw_item_id = raw_item_id.strip()
        if raw_item_id:
            item_ids.append(int(raw_item_id))
    return tuple(item_ids)


def build_shop_keyboard(
    items: list[ShoppingItem],
    *,
    categories_by_item_id: dict[int, str] | None = None,
) -> InlineKeyboardMarkup | None:
    if not items:
        return None
    keyboard_items = items
    if categories_by_item_id:
        keyboard_items = [
            item
            for _, category_items in group_items_by_category(
                items,
                categories_by_item_id=categories_by_item_id,
            )
            for item in category_items
        ]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"Got: {item.name}"[:64],
                    callback_data=callbacks.ShopBought(item_id=item.id).pack(),
                )
            ]
            for item in keyboard_items
        ]
    )


def build_shop_session_keyboard(
    items: list[ShopSessionItem],
) -> InlineKeyboardMarkup | None:
    rows = []
    keyboard_items = items
    if has_shop_categories(items):
        keyboard_items = [
            item
            for _, category_items in group_shop_session_items(items)
            for item in category_items
        ]
    for item_id, item_text, checked in (item[:3] for item in keyboard_items):
        if checked:
            continue
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"Got: {item_text}"[:64],
                    callback_data=callbacks.ShopBought(item_id=item_id).pack(),
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def refresh_shop_message(honeybuy: TelegramContext, message: Message) -> None:
    session_items = await honeybuy.storage.get_shop_session_items(
        chat_id=message.chat.id,
        message_id=message.message_id,
    )
    shop_items: list[ShopSessionItem] = [
        (
            row["item_id"],
            row["item_text"],
            bool(row["checked"]),
            row["category"],
        )
        for row in session_items
    ]
    sent = await delivery.edit(
        message,
        pages.shop_text(shop_items),
        reply_markup=build_shop_session_keyboard(shop_items),
    )
    if sent is None or sent.message_id == message.message_id:
        return
    await honeybuy.storage.create_shop_session(
        chat_id=message.chat.id,
        message_id=sent.message_id,
        items=[
            (row["item_id"], row["item_text"], row["category"]) for row in session_items
        ],
        checked_item_ids={row["item_id"] for row in session_items if row["checked"]},
    )
    await honeybuy.storage.save_bot_message(
        chat_id=message.chat.id,
        message_id=sent.message_id,
        kind="shop",
        item_ids=",".join(str(row["item_id"]) for row in session_items),
    )


def clear_list_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Clear list",
                    callback_data=callbacks.ClearList(action="confirm").pack(),
                ),
                InlineKeyboardButton(
                    text="Cancel",
                    callback_data=callbacks.ClearList(action="cancel").pack(),
                ),
            ]
        ]
    )


async def answer_item_result(
    honeybuy: TelegramContext,
    *,
    message: Message,
    title: str,
    kind: str,
    action: str,
    source: str,
    items: list[ShoppingItem],
    prefix: str = "",
    empty_text: str | None = None,
    edit: bool = False,
) -> None:
    record_shopping_action(action=action, source=source, count=len(items))
    deliver = delivery.edit if edit else delivery.send
    for text, page in pages.result_pages(
        title, items, prefix=prefix, empty_text=empty_text
    ):
        sent = await deliver(message, text)
        if sent is None:
            return
        deliver = delivery.send
        if page:
            await honeybuy.storage.save_bot_message(
                chat_id=sent.chat.id,
                message_id=sent.message_id,
                kind=kind,
                item_ids=",".join(str(item.id) for item in page),
            )


async def send_list(
    honeybuy: TelegramContext, message: Message, *, shop: bool = False
) -> None:
    items = await honeybuy.service.list_active_deduplicated(chat_id=message.chat.id)
    categories = await categorize_list_items(honeybuy, items)
    if categories:
        # Even a page containing only uncategorized items needs its heading on refresh.
        categories = {item.id: categories.get(item.id) or "Другое" for item in items}
    for text, page in pages.item_pages(items, categories, shop=shop):
        sent = await delivery.send(
            message,
            text,
            parse_mode=None if shop else "HTML",
            reply_markup=build_shop_keyboard(page, categories_by_item_id=categories)
            if shop
            else None,
        )
        if sent is None:
            return
        if shop:
            await honeybuy.storage.create_shop_session(
                chat_id=message.chat.id,
                message_id=sent.message_id,
                items=[
                    (item.id, format_item(item), categories.get(item.id))
                    for item in page
                ],
            )
        await honeybuy.storage.save_bot_message(
            chat_id=message.chat.id,
            message_id=sent.message_id,
            kind="shop" if shop else "list",
            item_ids=",".join(str(item.id) for item in page) or None,
        )


async def categorize_list_items(
    honeybuy: TelegramContext, items: list[ShoppingItem]
) -> dict[int, str]:
    if not items:
        return {}

    cached_by_name = await honeybuy.storage.get_cached_categories(
        [item.name for item in items]
    )
    categories_by_item_id = {
        item.id: cached_by_name[normalize_item_name(item.name)]
        for item in items
        if normalize_item_name(item.name) in cached_by_name
    }
    uncached_items = [
        {"id": item.id, "name": item.name}
        for item in items
        if item.id not in categories_by_item_id
    ]
    if not uncached_items or honeybuy.categorizer is None:
        return categories_by_item_id

    try:
        ai_categories = await honeybuy.categorizer.categorize(uncached_items)
    except Exception:
        logger.exception("Failed to categorize shopping list with AI")
        return categories_by_item_id

    categories_by_item_id.update(ai_categories)
    await honeybuy.storage.set_cached_categories(
        categories_by_name={
            item.name: category
            for item in items
            if (category := ai_categories.get(item.id)) is not None
        },
        ttl_seconds=honeybuy.settings.category_cache_ttl_seconds,
    )
    return categories_by_item_id


async def apply_parsed_command(
    honeybuy: TelegramContext,
    message: Message,
    parsed: ParsedCommand,
    *,
    transcript: str | None = None,
) -> None:
    prefix = f"Transcript: {transcript}\n\n" if transcript else ""
    source = "voice" if transcript else "text"

    if message.from_user is None:
        return

    if parsed.action == ParsedAction.ADD_ITEMS:
        added = [
            await honeybuy.service.add_item(
                chat_id=message.chat.id,
                name=item,
                user_id=message.from_user.id,
            )
            for item in parsed.items
        ]
        await answer_item_result(
            honeybuy,
            message=message,
            title="Added",
            prefix=prefix,
            kind="added",
            action="add",
            source=source,
            items=added,
        )
        return

    if parsed.action == ParsedAction.REMOVE_ITEMS:
        removed: list[ShoppingItem] = []
        for item in parsed.items:
            removed.extend(
                await honeybuy.service.remove_by_name(
                    chat_id=message.chat.id, name=item
                )
            )
        await answer_item_result(
            honeybuy,
            message=message,
            title="Removed",
            prefix=prefix,
            kind="removed",
            action="remove",
            source=source,
            items=removed,
        )
        return

    if parsed.action == ParsedAction.MARK_BOUGHT:
        bought: list[ShoppingItem] = []
        for item in parsed.items:
            bought.extend(
                await honeybuy.service.mark_bought_by_name(
                    chat_id=message.chat.id,
                    name=item,
                )
            )
        await answer_item_result(
            honeybuy,
            message=message,
            title="Marked bought",
            prefix=prefix,
            kind="bought",
            action="bought",
            source=source,
            items=bought,
        )
        return

    if parsed.action == ParsedAction.SHOW_LIST:
        if transcript:
            await delivery.send(message, f"Transcript: {transcript}")
        await send_list(honeybuy, message)
        return

    clarification = parsed.clarification_question or "I did not understand that."
    await delivery.send(message, prefix + clarification)


async def update_items_from_ids(
    honeybuy: TelegramContext,
    *,
    message: Message,
    item_ids: tuple[int, ...],
    action: ParsedAction,
    source: str,
) -> list[ShoppingItem]:
    updated: list[ShoppingItem] = []
    for item_id in item_ids:
        if action == ParsedAction.REMOVE_ITEMS:
            item = await honeybuy.service.remove_by_id(
                chat_id=message.chat.id,
                item_id=item_id,
            )
        elif action == ParsedAction.MARK_BOUGHT:
            item = await honeybuy.service.mark_bought_by_id(
                chat_id=message.chat.id,
                item_id=item_id,
            )
        else:
            item = None
        if item is not None:
            updated.append(item)

    result_action = (
        "Removed" if action == ParsedAction.REMOVE_ITEMS else "Marked bought"
    )
    kind = "removed" if action == ParsedAction.REMOVE_ITEMS else "bought"
    metric_action = "remove" if action == ParsedAction.REMOVE_ITEMS else "bought"
    await answer_item_result(
        honeybuy,
        message=message,
        title=result_action,
        kind=kind,
        action=metric_action,
        source=source,
        items=updated,
    )
    return updated


async def apply_reply_context_command(
    honeybuy: TelegramContext,
    *,
    message: Message,
    parsed: ParsedCommand,
    text: str,
    reply_to_message: Message | None = None,
) -> bool:
    if message.from_user is None:
        return False
    target_reply = reply_to_message or message.reply_to_message

    undo = is_undo_added_request(text) or (
        parsed.action == ParsedAction.REMOVE_ITEMS
        and is_last_added_reference(parsed.items)
    )
    is_reply = target_reply is not None or message.external_reply is not None
    refers_to_items = (
        is_reply
        and parsed.action in {ParsedAction.REMOVE_ITEMS, ParsedAction.MARK_BOUGHT}
        and is_context_item_reference(parsed.items)
    )
    if not (undo or refers_to_items):
        return False

    if target_reply is not None and target_reply.chat.id == message.chat.id:
        row = await honeybuy.storage.get_bot_message(
            chat_id=message.chat.id,
            message_id=target_reply.message_id,
        )
    elif undo and not is_reply:
        row = await honeybuy.storage.get_latest_bot_message(
            chat_id=message.chat.id,
            kind="added",
        )
    else:
        row = None

    if undo and (row is None or row["kind"] != "added"):
        await delivery.send(message, "I do not know which added items to undo.")
        return True
    if row is None:
        await delivery.send(message, "I cannot map that reply to shopping-list items.")
        return True

    item_ids = parse_item_ids(row["item_ids"])
    if not item_ids:
        await delivery.send(message, "That message has no tracked shopping items.")
        return True
    if row["kind"] != "added" and len(item_ids) > 1:
        await delivery.send(
            message, "That message has multiple items. Reply with the exact item name."
        )
        return True

    await update_items_from_ids(
        honeybuy,
        message=message,
        item_ids=item_ids,
        action=ParsedAction.REMOVE_ITEMS if undo else parsed.action,
        source="reply_context",
    )
    return True


async def list_items(message: Message, honeybuy: TelegramContext) -> None:
    if not await require_allowed(honeybuy, message):
        return
    await send_list(honeybuy, message)


async def shop(message: Message, honeybuy: TelegramContext) -> None:
    if not await require_allowed(honeybuy, message):
        return
    await send_list(honeybuy, message, shop=True)


async def add_item(message: Message, honeybuy: TelegramContext) -> None:
    if message.from_user is None or not await require_allowed(honeybuy, message):
        return
    name = command_argument(message.text, "/add")
    try:
        item = await honeybuy.service.add_item(
            chat_id=message.chat.id,
            name=name,
            user_id=message.from_user.id,
        )
    except ValueError:
        await delivery.send(message, "Usage: /add milk")
        return
    await answer_item_result(
        honeybuy,
        message=message,
        title="Added",
        kind="added",
        action="add",
        source="command",
        items=[item],
    )


async def remove_item(message: Message, honeybuy: TelegramContext) -> None:
    if not await require_allowed(honeybuy, message):
        return
    name = command_argument(message.text, "/remove")
    try:
        removed = await honeybuy.service.remove_by_name(
            chat_id=message.chat.id, name=name
        )
    except ValueError:
        await delivery.send(message, "Usage: /remove milk")
        return
    await answer_item_result(
        honeybuy,
        message=message,
        title="Removed",
        kind="removed",
        action="remove",
        source="command",
        items=removed,
    )


async def bought_item(message: Message, honeybuy: TelegramContext) -> None:
    if not await require_allowed(honeybuy, message):
        return
    name = command_argument(message.text, "/bought")
    try:
        bought = await honeybuy.service.mark_bought_by_name(
            chat_id=message.chat.id, name=name
        )
    except ValueError:
        await delivery.send(message, "Usage: /bought milk")
        return
    await answer_item_result(
        honeybuy,
        message=message,
        title="Marked bought",
        kind="bought",
        action="bought",
        source="command",
        items=bought,
    )


async def clear_bought(message: Message, honeybuy: TelegramContext) -> None:
    if not await require_allowed(honeybuy, message):
        return
    count = await honeybuy.service.clear_bought(chat_id=message.chat.id)
    record_shopping_action(action="clear_bought", source="command", count=count)
    await delivery.send(message, f"Cleared bought items: {count}")


async def clear_active(message: Message, honeybuy: TelegramContext) -> None:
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
    await delivery.send(
        message,
        "Clear the whole active shopping list in this chat?",
        reply_markup=clear_list_keyboard(),
    )


async def bought_callback(
    callback: CallbackQuery, honeybuy: TelegramContext, callback_data: callbacks.Bought
) -> None:
    if not await require_allowed_callback(honeybuy, callback):
        return
    item_id = callback_data.item_id
    item = await honeybuy.service.mark_bought_by_id(
        chat_id=callback.message.chat.id,
        item_id=item_id,
    )
    record_shopping_action(
        action="bought",
        source="button",
        count=1 if item else 0,
    )
    await delivery.ack(
        callback, "Marked bought" if item else "Item was already updated"
    )
    if callback.message:
        await delivery.send(
            callback.message, format_updated("Marked bought", [item] if item else [])
        )


async def shop_bought_callback(
    callback: CallbackQuery,
    honeybuy: TelegramContext,
    callback_data: callbacks.ShopBought,
) -> None:
    if not await require_allowed_callback(honeybuy, callback):
        return
    item_id = callback_data.item_id
    session = await honeybuy.storage.get_shop_session_items(
        chat_id=callback.message.chat.id,
        message_id=callback.message.message_id,
    )
    if not any(row["item_id"] == item_id for row in session):
        await delivery.ack(callback, "Invalid shopping button", show_alert=True)
        return
    item = await honeybuy.service.mark_bought_by_id(
        chat_id=callback.message.chat.id,
        item_id=item_id,
    )
    record_shopping_action(
        action="bought",
        source="shop_button",
        count=1 if item else 0,
    )
    await honeybuy.storage.set_shop_session_item_checked(
        chat_id=callback.message.chat.id,
        message_id=callback.message.message_id,
        item_id=item_id,
        checked=True,
    )
    await delivery.ack(callback, f"Got: {item.name}" if item else "Already updated")
    await refresh_shop_message(honeybuy, callback.message)


async def remove_callback(
    callback: CallbackQuery, honeybuy: TelegramContext, callback_data: callbacks.Remove
) -> None:
    if not await require_allowed_callback(honeybuy, callback):
        return
    item_id = callback_data.item_id
    item = await honeybuy.service.remove_by_id(
        chat_id=callback.message.chat.id,
        item_id=item_id,
    )
    record_shopping_action(
        action="remove",
        source="button",
        count=1 if item else 0,
    )
    await delivery.ack(callback, "Removed" if item else "Item was already updated")
    if callback.message:
        await delivery.send(
            callback.message, format_updated("Removed", [item] if item else [])
        )


async def clear_list_callback(
    callback: CallbackQuery,
    honeybuy: TelegramContext,
    callback_data: callbacks.ClearList,
) -> None:
    if not is_owner_user(
        user_id=callback.from_user.id,
        username=callback.from_user.username,
        settings=honeybuy.settings,
    ):
        await delivery.ack(
            callback, "Only the owner can clear the list", show_alert=True
        )
        return
    if not await require_allowed_callback(honeybuy, callback):
        return

    if callback_data.action == "cancel":
        await delivery.ack(callback, "Cancelled")
        await delivery.edit(callback.message, "Clear cancelled.")
        return

    count = await honeybuy.service.clear_active(chat_id=callback.message.chat.id)
    record_shopping_action(action="clear_active", source="button", count=count)
    await delivery.ack(callback, "Cleared")
    await delivery.edit(callback.message, f"Cleared active shopping items: {count}")


def build_router() -> Router:
    router = Router(name="shopping")
    router.message.register(list_items, Command("list"))
    router.message.register(shop, Command("shop"))
    router.message.register(add_item, Command("add"))
    router.message.register(remove_item, Command("remove"))
    router.message.register(bought_item, Command("bought"))
    router.message.register(clear_bought, Command("clear_bought"))
    router.message.register(clear_active, Command("clear"))
    router.callback_query.register(bought_callback, callbacks.Bought.filter())
    router.callback_query.register(shop_bought_callback, callbacks.ShopBought.filter())
    router.callback_query.register(remove_callback, callbacks.Remove.filter())
    router.callback_query.register(clear_list_callback, callbacks.ClearList.filter())
    return router
