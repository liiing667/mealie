from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pytest import MonkeyPatch
from sqlalchemy import select

import mealie.services.recipe.recipe_service as recipe_service_module
from mealie.db.db_setup import session_context
from mealie.db.models.recipe.recipe import RecipeModel
from mealie.lang.providers import get_locale_provider
from mealie.schema.recipe.request_helpers import RecipeDuplicate
from mealie.schema.user.user import PrivateUser
from mealie.services.recipe.recipe_service import RecipeService
from tests.utils import api_routes
from tests.utils.factories import random_string
from tests.utils.fixture_schemas import TestUser


def _create_linked_recipe(
    api_client: TestClient,
    user: TestUser,
    quantities: list[float],
) -> tuple[dict, list[str]]:
    name = random_string(12)
    create_response = api_client.post(api_routes.recipes, json={"name": name}, headers=user.token)
    assert create_response.status_code == 201, create_response.text
    slug = create_response.json()

    recipe_response = api_client.get(api_routes.recipes_slug(slug), headers=user.token)
    assert recipe_response.status_code == 200, recipe_response.text
    recipe = recipe_response.json()

    reference_ids = [uuid4() for _ in quantities]
    recipe["recipeIngredient"] = [
        {
            "referenceId": str(reference_id),
            "quantity": quantity,
            "note": f"Ingredient {index + 1}",
            "food": None,
            "unit": None,
        }
        for index, (quantity, reference_id) in enumerate(zip(quantities, reference_ids, strict=True))
    ]
    recipe["recipeInstructions"] = [
        {
            "id": str(uuid4()),
            "title": "",
            "text": f"Step {index + 1}",
            "ingredientReferences": [{"referenceId": str(reference_id)}],
            "noteReferences": [],
        }
        for index, reference_id in enumerate(reference_ids)
    ]

    update_response = api_client.put(
        api_routes.recipes_slug(slug), json=recipe, headers=user.token
    )
    assert update_response.status_code == 200, update_response.text

    reloaded = api_client.get(api_routes.recipes_slug(slug), headers=user.token)
    assert reloaded.status_code == 200, reloaded.text
    return reloaded.json(), [str(reference_id) for reference_id in reference_ids]


def _reference_ids(recipe: dict) -> list[str]:
    return [ingredient["referenceId"] for ingredient in recipe["recipeIngredient"]]


def _step_reference_ids(recipe: dict) -> list[str]:
    return [
        reference["referenceId"]
        for step in recipe["recipeInstructions"]
        for reference in step["ingredientReferences"]
        if reference.get("referenceId")
    ]


def _get_recipe(api_client: TestClient, user: TestUser, slug: str) -> dict:
    response = api_client.get(api_routes.recipes_slug(slug), headers=user.token)
    assert response.status_code == 200, response.text
    return response.json()


def test_duplicate_creates_independent_ingredient_and_step_references(
    api_client: TestClient, unique_user: TestUser
):
    quantities = [2.5, 1, 0.25]
    source, source_reference_ids = _create_linked_recipe(api_client, unique_user, quantities)
    source_slug = source["slug"]

    duplicate_response = api_client.post(
        api_routes.recipes_slug_duplicate(source_slug),
        json={"name": random_string(12)},
        headers=unique_user.token,
    )
    assert duplicate_response.status_code == 201, duplicate_response.text
    duplicate = duplicate_response.json()
    duplicate_slug = duplicate["slug"]

    duplicate_reference_ids = _reference_ids(duplicate)
    assert duplicate["id"] != source["id"]
    assert len(duplicate_reference_ids) == len(set(duplicate_reference_ids))
    assert set(duplicate_reference_ids).isdisjoint(source_reference_ids)
    assert [ingredient["quantity"] for ingredient in duplicate["recipeIngredient"]] == quantities
    assert sorted(_step_reference_ids(duplicate)) == sorted(duplicate_reference_ids)
    assert not set(_step_reference_ids(duplicate)) & set(source_reference_ids)

    # The original is untouched immediately after duplication.
    source_after_duplicate = _get_recipe(api_client, unique_user, source_slug)
    assert _reference_ids(source_after_duplicate) == source_reference_ids
    assert [ingredient["quantity"] for ingredient in source_after_duplicate["recipeIngredient"]] == quantities
    assert sorted(_step_reference_ids(source_after_duplicate)) == sorted(source_reference_ids)

    # A normal full-edit/reload cycle must preserve the copy's own links and quantities.
    duplicate["recipeIngredient"][0]["quantity"] = 9
    duplicate["recipeIngredient"][0]["note"] = "Edited duplicate quantity"
    edit_response = api_client.put(
        api_routes.recipes_slug(duplicate_slug), json=duplicate, headers=unique_user.token
    )
    assert edit_response.status_code == 200, edit_response.text

    edited_duplicate = _get_recipe(api_client, unique_user, duplicate_slug)
    assert edited_duplicate["recipeIngredient"][0]["quantity"] == 9
    assert edited_duplicate["recipeIngredient"][0]["note"] == "Edited duplicate quantity"
    assert _reference_ids(edited_duplicate) == duplicate_reference_ids
    assert sorted(_step_reference_ids(edited_duplicate)) == sorted(duplicate_reference_ids)

    source_after_edit = _get_recipe(api_client, unique_user, source_slug)
    assert _reference_ids(source_after_edit) == source_reference_ids
    assert [ingredient["quantity"] for ingredient in source_after_edit["recipeIngredient"]] == quantities

    # Copying the edited copy carries its current quantities and generates another independent set.
    second_duplicate_response = api_client.post(
        api_routes.recipes_slug_duplicate(duplicate_slug),
        json={"name": random_string(12)},
        headers=unique_user.token,
    )
    assert second_duplicate_response.status_code == 201, second_duplicate_response.text
    second_duplicate = second_duplicate_response.json()
    second_reference_ids = _reference_ids(second_duplicate)

    assert second_duplicate["id"] not in {source["id"], duplicate["id"]}
    assert second_duplicate["recipeIngredient"][0]["quantity"] == 9
    assert [ingredient["quantity"] for ingredient in second_duplicate["recipeIngredient"][1:]] == quantities[1:]
    assert set(second_reference_ids).isdisjoint(source_reference_ids)
    assert set(second_reference_ids).isdisjoint(duplicate_reference_ids)
    assert sorted(_step_reference_ids(second_duplicate)) == sorted(second_reference_ids)

    # Re-copying the original must not reuse either descendant's correlation ids.
    third_duplicate_response = api_client.post(
        api_routes.recipes_slug_duplicate(source_slug),
        json={"name": random_string(12)},
        headers=unique_user.token,
    )
    assert third_duplicate_response.status_code == 201, third_duplicate_response.text
    third_duplicate = third_duplicate_response.json()
    third_reference_ids = _reference_ids(third_duplicate)

    assert set(third_reference_ids).isdisjoint(source_reference_ids)
    assert set(third_reference_ids).isdisjoint(duplicate_reference_ids)
    assert set(third_reference_ids).isdisjoint(second_reference_ids)
    assert [ingredient["quantity"] for ingredient in third_duplicate["recipeIngredient"]] == quantities

    with session_context() as session:
        stored_recipes = session.scalars(
            select(RecipeModel).where(
                RecipeModel.slug.in_(
                    [source_slug, duplicate_slug, second_duplicate["slug"], third_duplicate["slug"]]
                )
            )
        ).all()
        stored_reference_ids = [
            ingredient.reference_id
            for recipe in stored_recipes
            for ingredient in recipe.recipe_ingredient
        ]

    assert len(stored_reference_ids) == len(set(stored_reference_ids))


def test_failed_duplicate_rolls_back_new_recipe_and_assets(
    api_client: TestClient, unique_user: TestUser, monkeypatch: MonkeyPatch
):
    source, _ = _create_linked_recipe(
        api_client,
        unique_user,
        [1.5, 2],
    )
    failed_name = random_string(12)
    user = PrivateUser.model_construct(
        id=UUID(unique_user.user_id),
        group_id=UUID(unique_user.group_id),
        household_id=UUID(unique_user.household_id),
        admin=False,
    )
    household = unique_user.repos.households.get_one(unique_user.household_id)
    assert household is not None
    service = RecipeService(
        unique_user.repos,
        user,
        household,
        translator=get_locale_provider("en-US"),
    )

    def fail_asset_copy(*args, **kwargs):
        raise OSError("simulated asset copy failure")

    monkeypatch.setattr(recipe_service_module, "copytree", fail_asset_copy)

    with pytest.raises(OSError, match="simulated asset copy failure"):
        service.duplicate_one(source["slug"], RecipeDuplicate(name=failed_name))

    with session_context() as session:
        failed_recipe = session.scalar(select(RecipeModel).where(RecipeModel.name == failed_name))
        assert failed_recipe is None
        source_recipe = session.scalar(select(RecipeModel).where(RecipeModel.slug == source["slug"]))
        assert source_recipe is not None
        assert [ingredient.quantity for ingredient in source_recipe.recipe_ingredient] == [1.5, 2]
