from functools import cached_property

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import UUID4

from mealie.routes._base.base_controllers import BaseUserController
from mealie.routes._base.controller import controller
from mealie.routes._base.mixins import HttpRepo
from mealie.routes._base.permissions import Perm, not_found, require
from mealie.schema import mapper
from mealie.schema.recipe.recipe_organizers import (
    OrganizerMerge,
    ToolCreate,
    ToolOnHandUpdate,
    ToolOut,
    ToolPagination,
    ToolSave,
)
from mealie.schema.recipe.recipe_tool import ToolWithRecipes
from mealie.schema.response.pagination import PaginationQuery

router = APIRouter(prefix="/tools", tags=["Organizer: Tools"])


@controller(router)
class RecipeToolController(BaseUserController):
    @cached_property
    def repo(self):
        return self.repos.tools

    @property
    def mixins(self) -> HttpRepo:
        return HttpRepo[ToolCreate, ToolOut, ToolCreate](self.repo, self.logger)

    @router.get("", response_model=ToolPagination)
    def get_all(self, q: PaginationQuery = Depends(PaginationQuery), search: str | None = None):
        response = self.repo.page_all(
            pagination=q,
            override=ToolOut,
            search=search,
        )

        response.set_pagination_guides(router.url_path_for("get_all"), q.model_dump())
        return response

    @router.post("", response_model=ToolOut, status_code=201, dependencies=[require(Perm.GROUP_ORGANIZE)])
    def create_one(self, data: ToolCreate):
        save_data = mapper.cast(data, ToolSave, group_id=self.group_id)
        return self.mixins.create_one(save_data)

    @router.get("/empty", response_model=list[ToolOut])
    def get_all_empty(self):
        """Returns a list of tools that are not used by any recipe"""
        return self.repo.get_empty()

    @router.post("/merge", response_model=ToolOut, dependencies=[require(Perm.GROUP_ORGANIZE)])
    def merge_tools(self, body: OrganizerMerge):
        """Merges the from_id tool into the to_id tool, then deletes from_id."""
        if body.from_id == body.to_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "from_id and to_id must be different")

        if not self.repo.get_one(body.from_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "from_id tool not found")
        if not self.repo.get_one(body.to_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "to_id tool not found")

        return self.repo.merge(body.from_id, body.to_id)

    @router.get("/{item_id}", response_model=ToolOut)
    def get_one(self, item_id: UUID4):
        return self.mixins.get_one(item_id)

    @router.patch("/{item_id}/on-hand", response_model=ToolOut, dependencies=[require(Perm.ANY_VALID_USER)])
    def set_on_hand(self, item_id: UUID4, data: ToolOnHandUpdate):
        """Marks a tool as on hand (or not) for the caller's household.

        Any member may change their own household's state; this must not become a way to rename or
        otherwise edit the tool, which is why it is a separate route from the organizer-only update.
        """

        if not self.repo.get_one(item_id):
            raise not_found("Not found.")

        return self.repo.set_on_hand(item_id, self.household_id, data.on_hand)

    @router.put("/{item_id}", response_model=ToolOut, dependencies=[require(Perm.GROUP_ORGANIZE)])
    def update_one(self, item_id: UUID4, data: ToolCreate):
        data = mapper.cast(data, ToolSave, group_id=self.group_id)
        return self.mixins.update_one(data, item_id)

    @router.delete("/{item_id}", response_model=ToolOut, dependencies=[require(Perm.GROUP_ORGANIZE)])
    def delete_one(self, item_id: UUID4):
        return self.mixins.delete_one(item_id)  # type: ignore

    @router.get("/slug/{tool_slug}", response_model=ToolWithRecipes)
    def get_one_by_slug(self, tool_slug: str):
        return self.repo.get_one(tool_slug, "slug", override_schema=ToolWithRecipes)
