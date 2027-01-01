from datetime import UTC, datetime, timedelta

import pytest

from honeybuy_tg.models import ItemIdentity
from honeybuy_tg.service import ShoppingListService
from honeybuy_tg.storage import (
    RecipeAliasConflictError,
    RecipeAlreadyExistsError,
    Storage,
)


class FakeItemNormalizer:
    def __init__(self):
        self.calls = []

    async def normalize(self, names):
        self.calls.append(tuple(names))
        identities = {}
        for name in names:
            if name in {"tomato paste", "томатная паста", "tomato paste, 60 g"}:
                identities[name] = ItemIdentity(
                    raw_name=name,
                    canonical_name="томатная паста",
                    canonical_key="tomato_paste",
                )
            elif name in {"green beans", "зелёная фасоль"}:
                identities[name] = ItemIdentity(
                    raw_name=name,
                    canonical_name="зелёная фасоль",
                    canonical_key="green_beans",
                )
            elif name in {"water", "вода", "water, 1000 g"}:
                identities[name] = ItemIdentity(
                    raw_name=name,
                    canonical_name="вода",
                    canonical_key="water",
                )
        return identities


@pytest.mark.asyncio
async def test_service_rejects_empty_item(tmp_path):
    service = ShoppingListService(Storage(tmp_path / "test.sqlite3"))
    await service.storage.init()

    with pytest.raises(ValueError, match="Item name is required"):
        await service.add_item(chat_id=1, name="   ", user_id=10)


@pytest.mark.asyncio
async def test_service_inline_capture_apply_preserves_normal_add_semantics(tmp_path):
    storage = Storage(tmp_path / "test.sqlite3")
    await storage.init()
    normalizer = FakeItemNormalizer()
    service = ShoppingListService(storage, item_normalizer=normalizer)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    token = "service-inline-token"
    await storage.authorize_chat(
        chat_id=-1001,
        chat_type="supergroup",
        title="Household",
        authorized_by=42,
    )
    await storage.create_inline_capture_intent(
        token=token,
        requester_id=42,
        target_chat_id=-1001,
        target_kind="supergroup",
        item_text="  tomato   paste  ",
        created_at=now,
        expires_at=now + timedelta(minutes=5),
        pending_limit=10,
    )

    item = await service.apply_inline_capture(
        token=token,
        requester_id=42,
        now=now,
    )

    assert item is not None
    assert item.chat_id == -1001
    assert item.name == "tomato paste"
    assert item.normalized_name == "tomato paste"
    assert item.canonical_name == "томатная паста"
    assert item.canonical_key == "tomato_paste"
    assert item.created_by == 42
    assert normalizer.calls == [("tomato paste",)]
    assert (
        await service.apply_inline_capture(
            token=token,
            requester_id=42,
            now=now,
        )
        is None
    )


@pytest.mark.asyncio
async def test_service_lists_active_items(tmp_path):
    service = ShoppingListService(Storage(tmp_path / "test.sqlite3"))
    await service.storage.init()

    await service.add_item(chat_id=1, name="Milk", user_id=10)
    await service.add_item(chat_id=1, name="Bread", user_id=10)

    items = await service.list_active(chat_id=1)

    assert [item.name for item in items] == ["Milk", "Bread"]


@pytest.mark.asyncio
async def test_service_adds_recipe_ingredients(tmp_path):
    service = ShoppingListService(Storage(tmp_path / "test.sqlite3"))
    await service.storage.init()

    recipe = await service.save_recipe(
        chat_id=1,
        name="Солянка",
        source_url=None,
        user_id=10,
        ingredients=[("fresh dill", "8 sprigs"), ("water", None)],
    )

    added = await service.add_recipe_ingredients(
        chat_id=1,
        recipe=recipe,
        user_id=10,
    )

    assert [item.name for item in added] == ["fresh dill, 8 sprigs", "water"]


@pytest.mark.asyncio
async def test_service_saves_pasted_recipe_without_source_url(tmp_path):
    service = ShoppingListService(Storage(tmp_path / "test.sqlite3"))
    await service.storage.init()

    recipe = await service.save_recipe(
        chat_id=1,
        name=" Pasted   pancakes ",
        source_url=None,
        user_id=10,
        ingredients=[(" flour ", " 200   g "), (" ", "bad")],
    )

    assert recipe.name == "Pasted pancakes"
    assert recipe.source_url is None
    assert [(ingredient.name, ingredient.quantity_text) for ingredient in recipe.ingredients] == [
        ("flour", "200 g")
    ]


@pytest.mark.asyncio
async def test_service_requires_explicit_recipe_overwrite(tmp_path):
    service = ShoppingListService(Storage(tmp_path / "test.sqlite3"))
    await service.storage.init()
    await service.save_recipe(
        chat_id=1,
        name="Pancakes",
        source_url=None,
        user_id=10,
        ingredients=[("flour", "200 g")],
    )

    with pytest.raises(RecipeAlreadyExistsError):
        await service.save_recipe(
            chat_id=1,
            name=" pancakes ",
            source_url=None,
            user_id=20,
            ingredients=[("milk", "300 ml")],
        )

    loaded = await service.get_recipe(chat_id=1, name="pancakes")
    assert loaded is not None
    assert [(ingredient.name, ingredient.quantity_text) for ingredient in loaded.ingredients] == [
        ("flour", "200 g")
    ]

    overwritten = await service.save_recipe(
        chat_id=1,
        name=" pancakes ",
        source_url=None,
        user_id=20,
        ingredients=[("milk", "300 ml")],
        overwrite=True,
    )

    assert [(ingredient.name, ingredient.quantity_text) for ingredient in overwritten.ingredients] == [
        ("milk", "300 ml")
    ]


@pytest.mark.asyncio
async def test_service_allows_recipe_overwrite_with_own_loose_alias(tmp_path):
    service = ShoppingListService(Storage(tmp_path / "test.sqlite3"))
    await service.storage.init()
    original = await service.save_recipe(
        chat_id=1,
        name="Солянка",
        source_url=None,
        user_id=10,
        ingredients=[("fresh dill", "8 sprigs")],
    )
    await service.add_recipe_alias(
        chat_id=1,
        recipe_name="солянка",
        alias="солянки",
        user_id=10,
    )

    with pytest.raises(RecipeAlreadyExistsError) as error:
        await service.save_recipe(
            chat_id=1,
            name="Солянка",
            source_url=None,
            user_id=20,
            ingredients=[("tomato paste", "60 g")],
        )

    assert error.value.recipe.id == original.id
    assert error.value.recipe.aliases == ("солянки",)

    overwritten = await service.save_recipe(
        chat_id=1,
        name="Солянка",
        source_url=None,
        user_id=20,
        ingredients=[("tomato paste", "60 g")],
        overwrite=True,
    )

    assert overwritten.id == original.id
    assert overwritten.aliases == ("солянки",)
    assert [(ingredient.name, ingredient.quantity_text) for ingredient in overwritten.ingredients] == [
        ("tomato paste", "60 g")
    ]


@pytest.mark.asyncio
async def test_service_rejects_recipe_name_matching_other_recipe_loose_alias(tmp_path):
    service = ShoppingListService(Storage(tmp_path / "test.sqlite3"))
    await service.storage.init()
    await service.save_recipe(
        chat_id=1,
        name="Борщ",
        source_url=None,
        user_id=10,
        ingredients=[("beetroot", "2")],
    )
    await service.add_recipe_alias(
        chat_id=1,
        recipe_name="борщ",
        alias="солянки",
        user_id=10,
    )

    with pytest.raises(RecipeAliasConflictError) as error:
        await service.save_recipe(
            chat_id=1,
            name="Солянка",
            source_url=None,
            user_id=20,
            ingredients=[("fresh dill", "8 sprigs")],
        )

    assert error.value.alias == "солянки"
    assert error.value.recipe.name == "Борщ"


@pytest.mark.asyncio
async def test_service_deletes_recipe(tmp_path):
    service = ShoppingListService(Storage(tmp_path / "test.sqlite3"))
    await service.storage.init()
    await service.save_recipe(
        chat_id=1,
        name="Pancakes",
        source_url=None,
        user_id=10,
        ingredients=[("flour", "200 g")],
    )

    deleted = await service.delete_recipe(chat_id=1, name="pancakes")

    assert deleted is not None
    assert deleted.name == "Pancakes"
    assert await service.get_recipe(chat_id=1, name="pancakes") is None


@pytest.mark.asyncio
async def test_service_reuses_recipe_by_alias(tmp_path):
    service = ShoppingListService(Storage(tmp_path / "test.sqlite3"))
    await service.storage.init()
    await service.save_recipe(
        chat_id=1,
        name="Pancakes",
        source_url=None,
        user_id=10,
        ingredients=[("flour", "200 g")],
    )

    aliased = await service.add_recipe_alias(
        chat_id=1,
        recipe_name="pancakes",
        alias="breakfast",
        user_id=10,
    )
    recipe = await service.get_recipe(chat_id=1, name="breakfast")

    assert aliased is not None
    assert aliased.aliases == ("breakfast",)
    assert recipe is not None
    added = await service.add_recipe_ingredients(
        chat_id=1,
        recipe=recipe,
        user_id=10,
    )
    assert [item.name for item in added] == ["flour, 200 g"]


@pytest.mark.asyncio
async def test_service_skips_active_recipe_ingredient_duplicates(tmp_path):
    service = ShoppingListService(Storage(tmp_path / "test.sqlite3"))
    await service.storage.init()

    recipe = await service.save_recipe(
        chat_id=1,
        name="Солянка",
        source_url=None,
        user_id=10,
        ingredients=[("fresh dill", "8 sprigs"), ("water", None)],
    )
    await service.add_recipe_ingredients(chat_id=1, recipe=recipe, user_id=10)

    added_again = await service.add_recipe_ingredients(
        chat_id=1,
        recipe=recipe,
        user_id=10,
    )

    assert added_again == []
    assert [item.name for item in await service.list_active(chat_id=1)] == [
        "fresh dill, 8 sprigs",
        "water",
    ]


@pytest.mark.asyncio
async def test_service_skips_recipe_ingredient_when_base_item_exists(tmp_path):
    service = ShoppingListService(Storage(tmp_path / "test.sqlite3"))
    await service.storage.init()

    await service.add_item(chat_id=1, name="tomato paste", user_id=10)
    recipe = await service.save_recipe(
        chat_id=1,
        name="Солянка",
        source_url=None,
        user_id=10,
        ingredients=[("tomato paste", "60 g"), ("lemon", "6 slices")],
    )

    added = await service.add_recipe_ingredients(
        chat_id=1,
        recipe=recipe,
        user_id=10,
    )

    assert [item.name for item in added] == ["lemon, 6 slices"]
    assert [item.name for item in await service.list_active(chat_id=1)] == [
        "tomato paste",
        "lemon, 6 slices",
    ]


@pytest.mark.asyncio
async def test_service_skips_recipe_ingredient_with_cross_language_identity(tmp_path):
    service = ShoppingListService(
        Storage(tmp_path / "test.sqlite3"),
        item_normalizer=FakeItemNormalizer(),
    )
    await service.storage.init()

    await service.add_item(chat_id=1, name="томатная паста", user_id=10)
    recipe = await service.save_recipe(
        chat_id=1,
        name="Солянка",
        source_url=None,
        user_id=10,
        ingredients=[("tomato paste", "60 g"), ("green beans", None)],
    )

    added = await service.add_recipe_ingredients(
        chat_id=1,
        recipe=recipe,
        user_id=10,
    )

    assert [item.name for item in added] == ["green beans"]
    assert [item.name for item in await service.list_active(chat_id=1)] == [
        "томатная паста",
        "green beans",
    ]


@pytest.mark.asyncio
async def test_service_marks_bought_by_cross_language_identity(tmp_path):
    service = ShoppingListService(
        Storage(tmp_path / "test.sqlite3"),
        item_normalizer=FakeItemNormalizer(),
    )
    await service.storage.init()

    await service.add_item(chat_id=1, name="green beans", user_id=10)

    bought = await service.mark_bought_by_name(chat_id=1, name="зелёная фасоль")

    assert [item.name for item in bought] == ["green beans"]
    assert await service.list_active(chat_id=1) == []


@pytest.mark.asyncio
async def test_service_deduplicates_existing_cross_language_active_items(tmp_path):
    service = ShoppingListService(
        Storage(tmp_path / "test.sqlite3"),
        item_normalizer=FakeItemNormalizer(),
    )
    await service.storage.init()

    await service.storage.add_item(chat_id=1, name="water", created_by=10)
    await service.storage.add_item(chat_id=1, name="вода", created_by=10)
    await service.storage.add_item(chat_id=1, name="water, 1000 g", created_by=10)

    items = await service.list_active_deduplicated(chat_id=1)

    assert [item.name for item in items] == ["water, 1000 g"]
    assert [item.name for item in await service.list_active(chat_id=1)] == [
        "water, 1000 g"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["remove_by_name", "mark_bought_by_name"])
@pytest.mark.parametrize(
    ("names", "query", "expected"),
    [
        (["сыр", "СЫР", "сырники", "сливочный сыр"], "Сыр", ["сыр", "СЫР"]),
        (["сыр"], "сливочный сыр", []),
        (["лукум"], "лук", []),
        (["сыр 1", "хлеб 1"], "сыр 1", ["сыр 1"]),
        (["сыр, 200 г", "сырники"], "сыр", ["сыр, 200 г"]),
        (["milk, bread"], "milk", []),
        (["milk, 2 eggs", "milk, 200 ml"], "milk", ["milk, 200 ml"]),
    ],
)
async def test_service_changes_only_equivalent_names_without_ai(
    tmp_path, action, names, query, expected
):
    service = ShoppingListService(Storage(tmp_path / "test.sqlite3"))
    await service.storage.init()
    for name in names:
        await service.add_item(chat_id=1, name=name, user_id=10)
    other = await service.add_item(chat_id=2, name=query, user_id=20)

    changed = await getattr(service, action)(chat_id=1, name=query)

    assert sorted(item.name for item in changed) == sorted(expected)
    assert sorted(item.name for item in await service.list_active(chat_id=1)) == sorted(
        name for name in names if name not in expected
    )
    assert await service.list_active(chat_id=2) == [other]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "legacy_key"),
    [("сыр 1", "1"), ("milk, bread", "milk"), ("milk, 2 eggs", "milk")],
)
async def test_legacy_lossy_key_cannot_select_unrelated_item(tmp_path, name, legacy_key):
    storage = Storage(tmp_path / "test.sqlite3")
    await storage.init()
    service = ShoppingListService(storage)
    original = await storage.add_item(
        chat_id=1, name=name, created_by=10, canonical_name=name, canonical_key=legacy_key
    )
    await storage.set_cached_item_identities(
        identities_by_name={name: ItemIdentity(name, name, legacy_key)}, ttl_seconds=60
    )

    assert await service.remove_by_name(chat_id=1, name=legacy_key) == []
    assert await service.list_active(chat_id=1) == [original]


@pytest.mark.asyncio
async def test_batch_resolves_once_per_row_in_request_order(tmp_path):
    storage = Storage(tmp_path / "test.sqlite3")
    await storage.init()
    service = ShoppingListService(storage, item_normalizer=FakeItemNormalizer())
    beans = await service.add_item(chat_id=1, name="green beans", user_id=10)
    milk = await service.add_item(chat_id=1, name="milk", user_id=10)
    other = await service.add_item(chat_id=2, name="tea", user_id=20)

    assert not await service.resolve_active_item_ids(chat_id=1, names=["milk", "tea"])
    assert await service.list_active(chat_id=1) == [beans, milk]

    ids = await service.resolve_active_item_ids(
        chat_id=1, names=["milk", "зелёная фасоль", "milk", "green beans"]
    )
    assert ids == [milk.id, beans.id]
    changed = await service.update_items_by_id(chat_id=1, item_ids=ids, action="bought")
    assert [item.id for item in changed] == ids
    assert await service.list_active(chat_id=1) == []
    assert await service.list_active(chat_id=2) == [other]


@pytest.mark.asyncio
async def test_dedup_keeps_literal_item_with_digit_after_comma(tmp_path):
    service = ShoppingListService(Storage(tmp_path / "test.sqlite3"))
    await service.storage.init()
    for name in ("milk", "milk, 2 eggs"):
        await service.add_item(chat_id=1, name=name, user_id=10)

    items = await service.list_active_deduplicated(chat_id=1)

    assert {item.name for item in items} == {"milk", "milk, 2 eggs"}
