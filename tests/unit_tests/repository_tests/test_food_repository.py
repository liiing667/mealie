import threading
from uuid import UUID

import pytest
import sqlalchemy as sa

from mealie.core.exceptions import FoodInUseError
from mealie.db.db_setup import SessionLocal
from mealie.db.models.recipe.ingredient import IngredientFoodSubstitutionModel
from mealie.repos.all_repositories import get_repositories
from mealie.schema.household.group_shopping_list import ShoppingListItemCreate, ShoppingListSave
from mealie.schema.recipe.recipe import RecipeDraft, RecipeOut
from mealie.schema.recipe.recipe_ingredient import (
    IngredientFoodAliasCreate,
    IngredientFoodOut,
    IngredientFoodSave,
    IngredientFoodSubstitutionCreate,
    RecipeIngredient,
    RecipeIngredientSubstitution,
)
from mealie.schema.response.pagination import PaginationQuery
from tests.utils.factories import random_string
from tests.utils.fixture_schemas import TestUser


def test_food_merger(unique_user: TestUser):
    recipe: RecipeOut | None = None
    database = unique_user.repos
    slug1 = random_string(10)

    food_1 = database.ingredient_foods.create(
        IngredientFoodSave(
            name=random_string(10),
            group_id=unique_user.group_id,
        )
    )

    food_2 = database.ingredient_foods.create(
        IngredientFoodSave(
            name=random_string(10),
            group_id=unique_user.group_id,
        )
    )

    recipe = database.recipes.create(
        RecipeDraft(
            name=slug1,
            user_id=unique_user.user_id,
            group_id=UUID(unique_user.group_id),
            recipe_ingredient=[
                RecipeIngredient(note="", food=food_1),  # type: ignore
                RecipeIngredient(note="", food=food_2),  # type: ignore
            ],
        )  # type: ignore
    )

    # Santiy check make sure recipe got created
    assert recipe.id is not None

    for ing in recipe.recipe_ingredient:
        assert ing.food.id in [food_1.id, food_2.id]  # type: ignore

    database.ingredient_foods.merge(food_2.id, food_1.id)

    recipe = database.recipes.get_one(recipe.slug)
    assert recipe

    for ingredient in recipe.recipe_ingredient:
        assert ingredient.food.id == food_1.id  # type: ignore


def test_food_merger_with_shopping_list_reference(unique_user: TestUser):
    """Merging a food that a shopping list item points at should move the reference, not fail."""
    database = unique_user.repos

    food_1 = database.ingredient_foods.create(IngredientFoodSave(name=random_string(10), group_id=unique_user.group_id))
    food_2 = database.ingredient_foods.create(IngredientFoodSave(name=random_string(10), group_id=unique_user.group_id))

    shopping_list = database.group_shopping_lists.create(
        ShoppingListSave(
            name=random_string(10),
            group_id=unique_user.group_id,
            user_id=unique_user.user_id,
        )
    )

    item = database.group_shopping_list_item.create(
        ShoppingListItemCreate(
            shopping_list_id=shopping_list.id,
            note=random_string(10),
            quantity=1,
            food_id=food_2.id,
        )
    )

    database.ingredient_foods.merge(food_2.id, food_1.id)

    updated_item = database.group_shopping_list_item.get_one(item.id)
    assert updated_item
    assert updated_item.food_id == food_1.id


def create_food_with_substitutions(user: TestUser, *, substitutions=None) -> IngredientFoodOut:
    return user.repos.ingredient_foods.create(
        IngredientFoodSave(
            name=random_string(10),
            group_id=user.group_id,
            substitutions=substitutions or [],
        )
    )


def substitution_pairs(user: TestUser, food_id) -> set[tuple]:
    """The (substitute food id, note) pairs currently stored against a food."""

    food = user.repos.ingredient_foods.get_one(food_id)
    assert food
    return {(sub.substitute_food_id, sub.note) for sub in food.substitutions}


def count_edges_touching(user: TestUser, food_id) -> int:
    stmt = (
        sa.select(sa.func.count())
        .select_from(IngredientFoodSubstitutionModel)
        .where(
            sa.or_(
                IngredientFoodSubstitutionModel.food_id == food_id,
                IngredientFoodSubstitutionModel.substitute_food_id == food_id,
            )
        )
    )
    return user.repos.session.execute(stmt).scalar_one()


def test_food_merger_moves_outbound_substitutions(unique_user: TestUser):
    """`from -> S` becomes `to -> S`, rather than being deleted along with the merged-away food."""

    target = create_food_with_substitutions(unique_user)
    substitute = create_food_with_substitutions(unique_user)
    source = create_food_with_substitutions(
        unique_user, substitutions=[IngredientFoodSubstitutionCreate(substitute_food_id=substitute.id)]
    )

    unique_user.repos.ingredient_foods.merge(source.id, target.id)

    assert substitution_pairs(unique_user, target.id) == {(substitute.id, None)}


def test_food_merger_repoints_inbound_substitutions(unique_user: TestUser):
    """`X -> from` becomes `X -> to`, or it is left pointing at a food that no longer exists."""

    target = create_food_with_substitutions(unique_user)
    source = create_food_with_substitutions(unique_user)
    referrer = create_food_with_substitutions(
        unique_user, substitutions=[IngredientFoodSubstitutionCreate(substitute_food_id=source.id)]
    )

    unique_user.repos.ingredient_foods.merge(source.id, target.id)

    assert substitution_pairs(unique_user, referrer.id) == {(target.id, None)}


def test_food_merger_drops_resulting_self_edges(unique_user: TestUser):
    """
    `from -> to` and `to -> from` both collapse into `to -> to` once the foods are one. This is
    the case a naive implementation ships broken.
    """

    target = create_food_with_substitutions(unique_user)
    source = create_food_with_substitutions(
        unique_user, substitutions=[IngredientFoodSubstitutionCreate(substitute_food_id=target.id)]
    )
    unique_user.repos.ingredient_foods.update(
        target.id,
        IngredientFoodSave(
            id=target.id,
            name=target.name,
            group_id=unique_user.group_id,
            substitutions=[IngredientFoodSubstitutionCreate(substitute_food_id=source.id)],
        ),
    )

    unique_user.repos.ingredient_foods.merge(source.id, target.id)

    assert substitution_pairs(unique_user, target.id) == set()
    assert count_edges_touching(unique_user, target.id) == 0


def test_food_merger_collapses_duplicate_substitutions(unique_user: TestUser):
    """Repointing must not produce a second `to -> S` and violate the unique constraint."""

    substitute = create_food_with_substitutions(unique_user)
    target = create_food_with_substitutions(
        unique_user, substitutions=[IngredientFoodSubstitutionCreate(substitute_food_id=substitute.id, note="keep me")]
    )
    source = create_food_with_substitutions(
        unique_user, substitutions=[IngredientFoodSubstitutionCreate(substitute_food_id=substitute.id, note="drop me")]
    )

    unique_user.repos.ingredient_foods.merge(source.id, target.id)

    assert substitution_pairs(unique_user, target.id) == {(substitute.id, "keep me")}


def test_food_merger_keeps_note_only_substitutions(unique_user: TestUser):
    """Note-only substitutions carry no food reference, so nothing about a merge can invalidate them."""

    target = create_food_with_substitutions(unique_user)
    source = create_food_with_substitutions(
        unique_user,
        substitutions=[
            IngredientFoodSubstitutionCreate(note="water and a bouillon cube"),
            IngredientFoodSubstitutionCreate(note="half butter half applesauce"),
        ],
    )

    unique_user.repos.ingredient_foods.merge(source.id, target.id)

    assert substitution_pairs(unique_user, target.id) == {
        (None, "water and a bouillon cube"),
        (None, "half butter half applesauce"),
    }


def test_food_delete_leaves_no_orphaned_substitutions(unique_user: TestUser):
    """Deleting a food must clean up substitutions in both directions, not just the ones it owns."""

    substitute = create_food_with_substitutions(unique_user)
    doomed = create_food_with_substitutions(
        unique_user,
        substitutions=[
            IngredientFoodSubstitutionCreate(substitute_food_id=substitute.id),
            IngredientFoodSubstitutionCreate(note="a textual workaround"),
        ],
    )
    referrer = create_food_with_substitutions(
        unique_user, substitutions=[IngredientFoodSubstitutionCreate(substitute_food_id=doomed.id)]
    )

    unique_user.repos.ingredient_foods.delete(doomed.id)

    assert count_edges_touching(unique_user, doomed.id) == 0
    assert substitution_pairs(unique_user, referrer.id) == set()
    assert substitution_pairs(unique_user, substitute.id) == set()


def create_recipe_with_ingredient(
    user: TestUser, food: IngredientFoodOut | None, substitute_food_ids: list | None = None
) -> RecipeOut:
    return user.repos.recipes.create(
        RecipeDraft(
            name=random_string(10),
            user_id=user.user_id,
            group_id=UUID(user.group_id),
            recipe_ingredient=[
                RecipeIngredient(
                    note="",
                    food=food,  # type: ignore
                    substitutions=[
                        RecipeIngredientSubstitution(substitute_food_id=food_id)
                        for food_id in substitute_food_ids or []
                    ],
                )
            ],
        )  # type: ignore
    )


def recipe_substitute_ids(user: TestUser, recipe: RecipeOut) -> list:
    """The substitute food ids stored against the recipe's only ingredient."""

    stored = user.repos.recipes.get_one(recipe.slug)
    assert stored
    return [sub.substitute_food_id for sub in stored.recipe_ingredient[0].substitutions]


def test_food_delete_removes_recipe_substitutions(unique_user: TestUser):
    """
    A food used only as a recipe-level substitute is still a reference. Left behind it points at
    a row that is gone, which renders as an empty substitutions popover and breaks the delete
    outright on Postgres, where the foreign key is enforced.
    """

    food = create_food_with_substitutions(unique_user)
    doomed = create_food_with_substitutions(unique_user)
    recipe = create_recipe_with_ingredient(unique_user, food, [doomed.id])

    assert recipe_substitute_ids(unique_user, recipe) == [doomed.id]

    unique_user.repos.ingredient_foods.delete(doomed.id)

    assert recipe_substitute_ids(unique_user, recipe) == []


def test_food_merger_repoints_recipe_substitutions(unique_user: TestUser):
    """`ingredient -> from` becomes `ingredient -> to`, rather than dying with the merged-away food."""

    food = create_food_with_substitutions(unique_user)
    target = create_food_with_substitutions(unique_user)
    source = create_food_with_substitutions(unique_user)
    recipe = create_recipe_with_ingredient(unique_user, food, [source.id])

    unique_user.repos.ingredient_foods.merge(source.id, target.id)

    assert recipe_substitute_ids(unique_user, recipe) == [target.id]


def test_food_merger_drops_resulting_recipe_self_substitutions(unique_user: TestUser):
    """
    An ingredient calling for one of the two foods and substituting the other ends up telling the
    reader to replace a food with itself, in both directions.
    """

    target = create_food_with_substitutions(unique_user)
    source = create_food_with_substitutions(unique_user)
    substituting_source = create_recipe_with_ingredient(unique_user, target, [source.id])
    substituting_target = create_recipe_with_ingredient(unique_user, source, [target.id])

    unique_user.repos.ingredient_foods.merge(source.id, target.id)

    assert recipe_substitute_ids(unique_user, substituting_source) == []
    assert recipe_substitute_ids(unique_user, substituting_target) == []


def test_food_merger_collapses_duplicate_recipe_substitutions(unique_user: TestUser):
    """Repointing must not leave the same substitute listed twice on one ingredient."""

    food = create_food_with_substitutions(unique_user)
    target = create_food_with_substitutions(unique_user)
    source = create_food_with_substitutions(unique_user)
    recipe = create_recipe_with_ingredient(unique_user, food, [target.id, source.id])

    unique_user.repos.ingredient_foods.merge(source.id, target.id)

    assert recipe_substitute_ids(unique_user, recipe) == [target.id]


def test_food_listing_query_count_does_not_grow_with_foods(unique_user: TestUser):
    """Aliases are loaded with the page, not one query per food (N+1)."""

    repo = unique_user.repos.ingredient_foods

    created: set = set()

    def add_foods(n: int):
        for _ in range(n):
            created.add(
                repo.create(
                    IngredientFoodSave(
                        name=random_string(10),
                        group_id=unique_user.group_id,
                        aliases=[IngredientFoodAliasCreate(name=random_string(10))],
                    )
                ).id
            )

    def statements_to_list_all() -> int:
        statements: list[str] = []

        def record(conn, cursor, statement, *args):
            statements.append(statement)

        engine = unique_user.repos.session.get_bind()
        sa.event.listen(engine, "before_cursor_execute", record)
        try:
            page = repo.page_all(PaginationQuery(page=1, per_page=-1))
        finally:
            sa.event.remove(engine, "before_cursor_execute", record)
        assert all(food.aliases for food in page.items if food.id in created)
        return len(statements)

    add_foods(3)
    few = statements_to_list_all()
    add_foods(12)
    assert statements_to_list_all() == few


def create_shopping_list_with_item(user: TestUser, food_id, *, note: str | None = None):
    """Creates a shopping list owned by the user and one item pointing at ``food_id``."""
    database = user.repos
    shopping_list = database.group_shopping_lists.create(
        ShoppingListSave(
            name=random_string(10),
            group_id=user.group_id,
            user_id=user.user_id,
        )
    )
    item = database.group_shopping_list_item.create(
        ShoppingListItemCreate(
            shopping_list_id=shopping_list.id,
            note=note or random_string(10),
            quantity=1,
            food_id=food_id,
        )
    )
    return shopping_list, item


def test_food_delete_blocked_while_shopping_list_references_it(unique_user: TestUser):
    """
    The chosen policy is explicit blocking. A food still referenced by a shopping list
    cannot be deleted, and the refusal is atomic: the food, its list link and every
    other list item stay exactly as they were.
    """
    database = unique_user.repos
    referenced_food = database.ingredient_foods.create(
        IngredientFoodSave(name=random_string(10), group_id=unique_user.group_id)
    )
    other_food = database.ingredient_foods.create(
        IngredientFoodSave(name=random_string(10), group_id=unique_user.group_id)
    )
    _, referenced_item = create_shopping_list_with_item(unique_user, referenced_food.id, note="keep me")
    _, other_item = create_shopping_list_with_item(unique_user, other_food.id, note="untouched")

    with pytest.raises(FoodInUseError):
        database.ingredient_foods.delete(referenced_food.id)

    # the blocked food and the referencing item are both still there and linked
    assert database.ingredient_foods.get_one(referenced_food.id) is not None
    stored_referenced_item = database.group_shopping_list_item.get_one(referenced_item.id)
    assert stored_referenced_item is not None
    assert stored_referenced_item.food_id == referenced_food.id
    assert stored_referenced_item.note == "keep me"

    # the other list's item and food are unaffected
    stored_other_item = database.group_shopping_list_item.get_one(other_item.id)
    assert stored_other_item is not None
    assert stored_other_item.food_id == other_food.id

    # once the references are removed, both foods delete successfully -- the guard is the
    # only thing standing between the food and deletion, and it clears with the references
    database.group_shopping_list_item.delete(other_item.id)
    database.ingredient_foods.delete(other_food.id)
    assert database.ingredient_foods.get_one(other_food.id) is None

    database.group_shopping_list_item.delete(referenced_item.id)
    database.ingredient_foods.delete(referenced_food.id)
    assert database.ingredient_foods.get_one(referenced_food.id) is None


def test_food_delete_block_counts_references_across_households(unique_user: TestUser):
    """
    Foods belong to a group while lists belong to households, so the guard counts every
    list item in the group -- a reference from any household blocks the group-level food.
    """
    database = unique_user.repos
    food = database.ingredient_foods.create(
        IngredientFoodSave(name=random_string(10), group_id=unique_user.group_id)
    )
    _, item = create_shopping_list_with_item(unique_user, food.id)

    assert database.ingredient_foods._count_shopping_list_item_references(food.id) == 1

    with pytest.raises(FoodInUseError):
        database.ingredient_foods.delete(food.id)

    assert database.group_shopping_list_item.get_one(item.id) is not None


def test_concurrent_deletes_of_referenced_food_all_blocked(unique_user: TestUser):
    """
    Concurrent deletion attempts must converge on the same result: every attempt is
    refused, the food survives and no reference is half-removed.
    """
    database = unique_user.repos
    food = database.ingredient_foods.create(
        IngredientFoodSave(name=random_string(10), group_id=unique_user.group_id)
    )
    _, item = create_shopping_list_with_item(unique_user, food.id)

    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def attempt_delete() -> None:
        session = None
        try:
            session = SessionLocal()
            barrier.wait()
            repos = get_repositories(
                session,
                group_id=UUID(unique_user.group_id),
                household_id=UUID(unique_user.household_id),
            )
            repos.ingredient_foods.delete(food.id)
        except BaseException as exc:  # noqa: BLE001 - collected per thread below
            errors.append(exc)
        finally:
            if session is not None:
                session.close()

    threads = [threading.Thread(target=attempt_delete) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not any(thread.is_alive() for thread in threads)
    assert len(errors) == 4
    assert all(isinstance(error, FoodInUseError) for error in errors)

    assert database.ingredient_foods.get_one(food.id) is not None
    stored_item = database.group_shopping_list_item.get_one(item.id)
    assert stored_item is not None
    assert stored_item.food_id == food.id
