from xml.etree import ElementTree

from honeybuy_tg.formatting import format_items, format_shop_mode
from honeybuy_tg.telegram.pages import item_pages, result_pages, text_pages
from tests.test_formatting import item


def test_short_pages_match_list_and_shop_formatters():
    items = [item(1, "A&B"), item(2, "milk"), item(3, "peas")]
    for categories in ({}, {1: "🥦 <Veg>", 2: "Dairy", 3: "🥦 <Veg>"}):
        listing = format_items(items, categories_by_item_id=categories, html=True)
        checklist = format_shop_mode(items, categories_by_item_id=categories)
        assert list(item_pages(items, categories)) == [(listing, items)]
        assert list(item_pages(items, categories, shop=True)) == [(checklist, items)]


def test_oversized_html_row_preserves_entities_and_original_item():
    name = "<lettuce> " + "&" * 5000
    category = "🥦 <Greens & herbs>"
    original = item(1, name)

    ((html, rows),) = item_pages([original], {1: category})

    assert len(html) <= 4096
    root = ElementTree.fromstring(f"<page>{html}</page>")
    visible = "".join(root.itertext())
    assert category in visible and "<lettuce> &&" in visible
    assert rows == [original] and rows[0].name == name


def test_giant_plain_line_survives_multiple_splits():
    line = "abc🍋" * 3000
    pages = list(text_pages(line))
    assert all(0 < len(page) <= 4096 for page in pages)
    assert "".join(pages) == line


def test_long_transcript_is_sent_once_without_unrelated_item_context():
    transcript = "Transcript: " + "слово " * 1600 + "конец"
    items = [item(i, f"product {i:02d} " + "x" * 95) for i in range(50)]

    pages = list(result_pages(transcript, items))

    assert all(0 < len(text) <= 4096 for text, _ in pages)
    assert "".join(text for text, _ in pages).count(transcript) == 1
    assert [row for _, rows in pages for row in rows] == items
    for text, rows in pages:
        assert rows == [row for row in items if row.name in text]
