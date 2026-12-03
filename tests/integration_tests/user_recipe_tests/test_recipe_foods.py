from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient

from mealie.core.exceptions import FoodInUseError
from mealie.schema.household.group_shopping_list import (
    ShoppingListItemCreate,
    ShoppingListSave,
)
from mealie.schema.recipe.recipe_ingredient import (
    IngredientFoodCreate,
    IngredientFoodOut,
    IngredientFoodSave,
)
from tests import utils
from tests.utils import api_routes
from tests.utils.factories import random_string
from tests.utils.fixture_schemas import TestUser


@pytest.fixture(scope="function")
def food(api_client: TestClient, unique_user: TestUser) -> Generator[dict]:
    data = IngredientFoodCreate(
        name=random_string(10),
        description=random_string(10),
    ).model_dump(by_alias=True)

    response = api_client.post(api_routes.foods, json=data, headers=unique_user.token)

    assert response.status_code == 201

    yield response.json()

    response = api_client.delete(api_routes.foods_item_id(response.json()["id"]), headers=unique_user.token)


def test_create_food(api_client: TestClient, unique_user: TestUser):
    data = IngredientFoodCreate(
        name=random_string(10),
        description=random_string(10),
    ).model_dump(by_alias=True)

    response = api_client.post(api_routes.foods, json=data, headers=unique_user.token)
    assert response.status_code == 201


def test_read_food(api_client: TestClient, food: dict, unique_user: TestUser):
    response = api_client.get(api_routes.foods_item_id(food["id"]), headers=unique_user.token)
    assert response.status_code == 200

    as_json = response.json()

    assert as_json["id"] == food["id"]
    assert as_json["name"] == food["name"]
    assert as_json["description"] == food["description"]


def test_update_food(api_client: TestClient, food: dict, unique_user: TestUser):
    update_data = {
        "id": food["id"],
        "name": random_string(10),
        "description": random_string(10),
    }
    response = api_client.put(
        api_routes.foods_item_id(food["id"]),
        json=update_data,
        headers=unique_user.token,
    )
    assert response.status_code == 200
    as_json = response.json()

    assert as_json["id"] == food["id"]
    assert as_json["name"] == update_data["name"]
    assert as_json["description"] == update_data["description"]


def test_delete_food(api_client: TestClient, food: dict, unique_user: TestUser):
    id = food["id"]

    response = api_client.delete(api_routes.foods_item_id(id), headers=unique_user.token)

    assert response.status_code == 200

    response = api_client.get(api_routes.foods_item_id(id), headers=unique_user.token)
    assert response.status_code == 404


def test_food_extras(
    api_client: TestClient,
    unique_user: TestUser,
):
    key_str_1 = random_string()
    val_str_1 = random_string()

    key_str_2 = random_string()
    val_str_2 = random_string()

    # create a food with extras
    new_food_data: dict = {"name": random_string()}
    new_food_data["extras"] = {key_str_1: val_str_1}

    response = api_client.post(api_routes.foods, json=new_food_data, headers=unique_user.token)
    food_as_json = utils.assert_deserialize(response, 201)

    # make sure the extra persists
    extras = food_as_json["extras"]
    assert key_str_1 in extras
    assert extras[key_str_1] == val_str_1

    # add more extras to the food
    food_as_json["extras"][key_str_2] = val_str_2

    response = api_client.put(
        api_routes.foods_item_id(food_as_json["id"]),
        json=food_as_json,
        headers=unique_user.token,
    )
    food_as_json = utils.assert_deserialize(response, 200)

    # make sure both the new extra and original extra persist
    extras = food_as_json["extras"]
    assert key_str_1 in extras
    assert key_str_2 in extras
    assert extras[key_str_1] == val_str_1
    assert extras[key_str_2] == val_str_2


def _create_food_via_repos(unique_user: TestUser) -> IngredientFoodOut:
    return unique_user.repos.ingredient_foods.create(
        IngredientFoodSave(name=random_string(12), group_id=unique_user.group_id)
    )


def _create_shopping_list_via_repos(unique_user: TestUser):
    return unique_user.repos.group_shopping_lists.create(
        ShoppingListSave(
            name=random_string(12),
            group_id=unique_user.group_id,
            user_id=unique_user.user_id,
        )
    )


def _add_list_item_via_api(
    api_client: TestClient, user: TestUser, shopping_list_id, food_id, note: str
) -> dict:
    response = api_client.post(
        api_routes.households_shopping_items,
        json={
            "shopping_list_id": str(shopping_list_id),
            "note": note,
            "quantity": 1,
            "food_id": str(food_id),
        },
        headers=user.token,
    )
    assert response.status_code == 201, response.text
    return response.json()["createdItems"][0]


def test_delete_food_referenced_by_shopping_list_is_blocked_and_list_stays_consistent(
    api_client: TestClient, unique_user: TestUser
):
    """
    Deleting a food that a shopping list item references is explicitly blocked with 409.
    The food and the referencing item survive unchanged; list detail, item reads and the
    food read all still resolve the name, and another list item using a different food is
    unaffected. Once the references are removed the same delete succeeds.
    """
    blocked_food = _create_food_via_repos(unique_user)
    other_food = _create_food_via_repos(unique_user)
    shopping_list = _create_shopping_list_via_repos(unique_user)

    referenced_item = _add_list_item_via_api(
        api_client, unique_user, shopping_list.id, blocked_food.id, "referenced ingredient"
    )
    other_item = _add_list_item_via_api(
        api_client, unique_user, shopping_list.id, other_food.id, "unrelated ingredient"
    )

    delete_response = api_client.delete(
        api_routes.foods_item_id(blocked_food.id), headers=unique_user.token
    )
    assert delete_response.status_code == 409
    error_detail = delete_response.json()["detail"]
    assert error_detail["error"] is True
    # The message is the en-US source string; the contract is that it names the dependency.
    assert "shopping list" in error_detail["message"].lower()
    assert str(blocked_food.id) in error_detail["exception"]

    # the food is still there with its name
    food_response = api_client.get(api_routes.foods_item_id(blocked_food.id), headers=unique_user.token)
    assert food_response.status_code == 200
    assert food_response.json()["name"] == blocked_food.name

    # list detail agrees with the database: no phantom reference / blank name
    list_response = api_client.get(
        api_routes.households_shopping_lists_item_id(shopping_list.id),
        headers=unique_user.token,
    )
    assert list_response.status_code == 200
    list_items = {item["id"]: item for item in list_response.json()["listItems"]}

    rendered_referenced = list_items[referenced_item["id"]]
    assert rendered_referenced["foodId"] == str(blocked_food.id)
    assert rendered_referenced["food"] is not None
    assert rendered_referenced["food"]["id"] == str(blocked_food.id)
    assert rendered_referenced["food"]["name"] == blocked_food.name

    rendered_other = list_items[other_item["id"]]
    assert rendered_other["foodId"] == str(other_food.id)
    assert rendered_other["food"]["name"] == other_food.name

    # the single-item detail endpoint resolves the same food
    item_response = api_client.get(
        api_routes.households_shopping_items_item_id(referenced_item["id"]),
        headers=unique_user.token,
    )
    assert item_response.status_code == 200
    assert item_response.json()["food"]["id"] == str(blocked_food.id)
    assert item_response.json()["food"]["name"] == blocked_food.name

    # removing the references unblocks the deletion and leaves no phantom behind
    for item_id in (referenced_item["id"], other_item["id"]):
        item_delete = api_client.delete(
            api_routes.households_shopping_items_item_id(item_id),
            headers=unique_user.token,
        )
        assert item_delete.status_code == 200, item_delete.text

    assert (
        api_client.delete(api_routes.foods_item_id(blocked_food.id), headers=unique_user.token).status_code
        == 200
    )
    assert (
        api_client.delete(api_routes.foods_item_id(other_food.id), headers=unique_user.token).status_code
        == 200
    )


def test_blocked_food_renders_identically_for_second_household_member(
    api_client: TestClient, user_tuple: list[TestUser]
):
    """
    A second member of the same household opening the list must see the same consistent
    result: the blocked food still resolves to its name for every household member.
    """
    owner, member = user_tuple
    food = owner.repos.ingredient_foods.create(
        IngredientFoodSave(name=random_string(12), group_id=owner.group_id)
    )
    shopping_list = owner.repos.group_shopping_lists.create(
        ShoppingListSave(
            name=random_string(12),
            group_id=owner.group_id,
            user_id=owner.user_id,
        )
    )
    item = owner.repos.group_shopping_list_item.create(
        ShoppingListItemCreate(
            shopping_list_id=shopping_list.id,
            note=random_string(10),
            quantity=1,
            food_id=food.id,
        )
    )

    # the owner's delete is refused at the repository boundary (the same policy the API maps to 409)
    with pytest.raises(FoodInUseError):
        owner.repos.ingredient_foods.delete(food.id)

    member_list_response = api_client.get(
        api_routes.households_shopping_lists_item_id(shopping_list.id),
        headers=member.token,
    )
    assert member_list_response.status_code == 200
    member_items = {item_out["id"]: item_out for item_out in member_list_response.json()["listItems"]}
    rendered = member_items[str(item.id)]
    assert rendered["foodId"] == str(food.id)
    assert rendered["food"] is not None
    assert rendered["food"]["id"] == str(food.id)
    assert rendered["food"]["name"] == food.name

    # the owner sees the same payload through the API
    owner_list_response = api_client.get(
        api_routes.households_shopping_lists_item_id(shopping_list.id),
        headers=owner.token,
    )
    assert owner_list_response.status_code == 200
    owner_items = {item_out["id"]: item_out for item_out in owner_list_response.json()["listItems"]}
    assert owner_items[str(item.id)]["food"]["name"] == food.name
