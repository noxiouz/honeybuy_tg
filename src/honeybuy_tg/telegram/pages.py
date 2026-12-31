"""Telegram-sized messages and the shopping items visible on each page."""

from collections.abc import Iterator
from html import escape

from honeybuy_tg.formatting import (
    SHOP_HEADER,
    ShopSessionItem,
    format_item,
    format_items,
    format_shop_session,
    format_updated,
    group_items_by_category,
)
from honeybuy_tg.models import ShoppingItem

MAX_TEXT = 4096
MAX_SHOP_BUTTONS = 100
type ItemPage = tuple[str, list[ShoppingItem]]


def text_pages(text: str) -> Iterator[str]:
    """Keep complete lines together unless one line alone exceeds the limit."""
    start = 0
    while len(text) - start > MAX_TEXT:
        end = text.rfind("\n", start, start + MAX_TEXT + 1)
        if end <= start:
            end = start + MAX_TEXT
        page = text[start:end]
        if page.strip():
            yield page
        start = end + int(text[end] == "\n")
    if text[start:].strip():
        yield text[start:]


def _fit(text: str, limit: int, *, html: bool = False) -> str:
    rendered = escape(text) if html else text
    if len(rendered) <= limit:
        return rendered
    # Never leave half an HTML entity before the ellipsis.
    prefix = rendered[:limit - 1]
    if html and prefix.rfind("&") > prefix.rfind(";"):
        prefix = prefix[:prefix.rfind("&")]
    return prefix + "…"


def shop_text(items: list[ShopSessionItem]) -> str:
    """Both checkbox markers take one character, so refresh keeps the same budget."""
    rows: list[ShopSessionItem] = [
        (*item[:3], _fit(item[3], MAX_TEXT // 2) if len(item) > 3 and item[3] else None)
        for item in items
    ]
    return _fit(format_shop_session(rows), MAX_TEXT)


def item_pages(
    items: list[ShoppingItem],
    categories: dict[int, str],
    *,
    shop: bool = False,
) -> Iterator[ItemPage]:
    if not items:
        yield (format_shop_session([]) if shop else format_items([])), []
        return
    groups = (
        group_items_by_category(items, categories_by_item_id=categories)
        if categories else [("", items)]
    )
    title = SHOP_HEADER if shop else "<b>Shopping list</b>"
    if shop and not categories:
        title += "\n"
    for text, page in _pages(title, groups, shop=shop, html=not shop):
        # Preserve insertion order in single-message shopping sessions.
        yield text, items if len(page) == len(items) else page


def result_pages(
    title: str,
    items: list[ShoppingItem],
    *,
    prefix: str = "",
    empty_text: str | None = None,
) -> Iterator[ItemPage]:
    """Keep a transcript with short results, but never repeat it on continuations."""
    if not items:
        for part in text_pages(prefix + (empty_text or format_updated(title, []))):
            yield part, []
        return
    if prefix:
        full = prefix + format_updated(title, items)
        if len(full) <= MAX_TEXT:
            yield full, items
            return
        for part in text_pages(prefix.rstrip()):
            yield part, []
    if len(title) > MAX_TEXT // 2:
        for part in text_pages(title):
            yield part, []
        title = ""
    yield from _pages(title, [("", items)])


def _pages(
    title: str,
    groups: list[tuple[str, list[ShoppingItem]]],
    *,
    shop: bool = False,
    html: bool = False,
) -> Iterator[ItemPage]:
    marker = "☐ " if shop else "• "
    text = title
    page: list[ShoppingItem] = []
    for category, group in groups:
        heading = ""
        if category:
            label = _fit(category, MAX_TEXT // 2, html=html)
            heading = f"\n\n{label}" if shop else f"\n\n<b>{label}</b>"
        for index, item in enumerate(group):
            # Only shorten a row if it cannot fit even on a fresh page.
            budget = MAX_TEXT - len(title) - len(heading) - len(marker) - 1
            row = marker + _fit(format_item(item), budget, html=html)
            prefix = heading if index == 0 else ""
            if page and (
                len(text) + len(prefix) + 1 + len(row) > MAX_TEXT
                or (shop and len(page) == MAX_SHOP_BUTTONS)
            ):
                yield text, page
                text, page, prefix = title, [], heading
            text += prefix + ("\n" if text else "") + row
            page.append(item)
    if page:
        yield text, page
