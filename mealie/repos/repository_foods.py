from collections.abc import Sequence

from pydantic import UUID4
from sqlalchemy import func, select, update
from sqlalchemy.orm import joinedload, with_expression

from mealie.core.exceptions import FoodInUseError
from mealie.db.models.household.shopping_list import ShoppingList, ShoppingListItem
from mealie.db.models.recipe.ingredient import (
    IngredientFoodModel,
    RecipeIngredientModel,
    RecipeIngredientSubstitutionModel,
)
from mealie.schema.recipe.recipe_ingredient import IngredientFoodOut

from .repository_generic import GroupRepositoryGeneric


class RepositoryFood(GroupRepositoryGeneric[IngredientFoodOut, IngredientFoodModel]):
    def _count_shopping_list_item_references(self, food_id: UUID4) -> int:
        """
        Counts shopping list items pointing at the food across every household in this
        repository's group.

        Foods are group-scoped while shopping lists are household-scoped, so the check must
        join through the list to the group rather than filtering by the repository's
        household (food repos are not household-scoped). `ShoppingListItem.food_id` is a
        plain FK with no ORM relationship back to the food, which is why the count is
        written explicitly here.
        """

        stmt = (
            select(func.count(ShoppingListItem.id))
            .join(ShoppingList, ShoppingListItem.shopping_list_id == ShoppingList.id)
            .where(ShoppingListItem.food_id == food_id)
        )
        if self.group_id:
            stmt = stmt.where(ShoppingList.group_id == self.group_id)

        return int(self.session.scalar(stmt) or 0)

    def delete(self, value, match_key: str | None = None) -> IngredientFoodOut:
        """
        Deletes a food only when no shopping list item references it.

        The policy is explicit blocking rather than silently orphaning the reference:
        SQLite does not enforce the foreign key by default, so the generic delete used to
        remove the food while `shopping_list_items.food_id` kept pointing at it. The list
        then serialized an item with no resolvable food name -- a blank row -- and the
        database held a phantom reference that survived refreshes and exports. Refusing
        the delete (surfaced as 409 by `HttpRepo`) leaves the food and every list item
        untouched; the user can merge the food or remove/repoint the items first.

        The count and the delete run on the repository's session/transaction, and the
        generic delete rolls back and re-raises on any failure, so a failed deletion can
        never remove the in-use association.
        """

        match_key = match_key or self.primary_key
        food = self._query_one(value, match_key)

        reference_count = self._count_shopping_list_item_references(food.id)
        if reference_count:
            raise FoodInUseError(
                f"Food {food.id} is referenced by {reference_count} shopping list "
                "item(s); remove those items or merge the food into another food before "
                "deleting it."
            )

        return super().delete(value, match_key)

    def _query(self, override_schema=None, with_options=True):
        q = super()._query(override_schema=override_schema, with_options=with_options)
        count_sq = (
            select(func.count(func.distinct(RecipeIngredientModel.recipe_id)))
            .where(RecipeIngredientModel.food_id == IngredientFoodModel.id)
            .correlate(IngredientFoodModel)
            .scalar_subquery()
        )
        return q.options(with_expression(IngredientFoodModel.recipe_count, count_sq))

    def _get_food(self, id: UUID4) -> IngredientFoodModel:
        stmt = select(self.model).filter_by(**self._filter_builder(**{"id": id}))
        return self.session.execute(stmt).scalars().one()

    def get_empty(self) -> Sequence[IngredientFoodModel]:
        # a food is only "unused" if it's absent from both recipe ingredients and
        # shopping list items; IngredientFoodModel has no ORM relationship to
        # ShoppingListItem, so we check the latter via an EXISTS subquery
        used_in_shopping_lists = (
            select(ShoppingListItem.id)
            .where(ShoppingListItem.food_id == IngredientFoodModel.id)
            .correlate(IngredientFoodModel)
            .exists()
        )
        stmt = (
            select(IngredientFoodModel)
            .filter(~IngredientFoodModel.ingredients.any(), ~used_in_shopping_lists)
            .filter_by(**self._filter_builder())
        )
        return self.session.execute(stmt).scalars().all()

    def _merge_substitutions(self, from_model: IngredientFoodModel, to_model: IngredientFoodModel) -> None:
        """
        Moves both directions of the merged-away food's substitutions onto the target.

        Left alone these are cascade-deleted with the food, silently dropping substitutions
        the user never touched. Substitutions that would become self-referential or duplicate once
        the two foods are one are deliberately left behind to go with it.
        """

        to_food = to_model.id

        # both sides are read up front, so the sets aren't invalidated as rows are moved
        existing_substitute_ids = {row.substitute_food_id for row in to_model.substitutions if row.substitute_food_id}
        existing_source_ids = {row.food_id for row in to_model.substitution_references}
        outbound = list(from_model.substitutions)
        inbound = list(from_model.substitution_references)

        for row in outbound:
            if row.substitute_food_id is not None:
                # `from -> to` becomes a self-substitution once the foods are one, and
                # `from -> S` duplicates an existing `to -> S`
                if row.substitute_food_id == to_food or row.substitute_food_id in existing_substitute_ids:
                    continue

                existing_substitute_ids.add(row.substitute_food_id)

            # note-only substitutions carry no food reference and always survive the merge
            to_model.substitutions.append(row)

        for row in inbound:
            # `to -> from` is the mirror self-substitution, and `X -> from` duplicates an `X -> to`
            if row.food_id == to_food or row.food_id in existing_source_ids:
                continue

            existing_source_ids.add(row.food_id)
            to_model.substitution_references.append(row)

    def _merge_recipe_substitutions(self, from_food: UUID4, to_food: UUID4) -> None:
        """
        Repoints the recipe-tier substitutions aimed at the merged-away food.

        These rows hang off ingredient lines rather than off the food, so moving the ingredients
        does not carry them along; left alone they are cascade-deleted with the food, dropping
        substitutions the recipes still want. Rows that would become self-referential or
        duplicate once the two foods are one are deleted instead, since that is what they say.
        """

        # both ids are matched, so this reads the same whether or not the ingredient move has
        # been flushed yet: either way those ingredients end up calling for the target
        merged_food_ids = [from_food, to_food]
        stmt = (
            select(RecipeIngredientSubstitutionModel)
            .filter(RecipeIngredientSubstitutionModel.substitute_food_id.in_(merged_food_ids))
            .options(joinedload(RecipeIngredientSubstitutionModel.ingredient))
            .order_by(
                RecipeIngredientSubstitutionModel.ingredient_id,
                RecipeIngredientSubstitutionModel.position,
            )
        )

        # the recipe tier has no unique constraint to lean on, so duplicates are collapsed here,
        # keeping the first the same way the schema does when it prunes a payload
        repointed_ingredient_ids: set[int] = set()
        repointed_ids: list[UUID4] = []
        for row in self.session.execute(stmt).unique().scalars().all():
            if row.ingredient.food_id in merged_food_ids or row.ingredient_id in repointed_ingredient_ids:
                self.session.delete(row)
                continue

            repointed_ingredient_ids.add(row.ingredient_id)
            repointed_ids.append(row.id)

        # the session doesn't autoflush, and deleting the food actively loads its substitution rows
        # to cascade over them, so the repoint is written straight to the database rather than left
        # pending on the rows, where it would be read back still pointing at the old food
        if repointed_ids:
            self.session.execute(
                update(RecipeIngredientSubstitutionModel)
                .where(RecipeIngredientSubstitutionModel.id.in_(repointed_ids))
                .values(substitute_food_id=to_food)
            )

    def merge(self, from_food: UUID4, to_food: UUID4) -> IngredientFoodOut | None:
        from_model = self._get_food(from_food)
        to_model = self._get_food(to_food)

        to_model.ingredients += from_model.ingredients
        self._merge_substitutions(from_model, to_model)
        self._merge_recipe_substitutions(from_food, to_food)

        # Shopping list items reference the food directly rather than through the ingredients
        # relationship, so they have to be repointed explicitly. Without this the delete below
        # either violates a foreign key constraint or leaves the item pointing at a missing food.
        self.session.execute(
            update(ShoppingListItem).where(ShoppingListItem.food_id == from_food).values(food_id=to_food)
        )

        try:
            self.session.delete(from_model)
            self.session.commit()
        except Exception as e:
            self.session.rollback()
            raise e

        return self.get_one(to_food)
