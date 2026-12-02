"""Autonomous-microscopy recipe routes."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from glados_pycromanager.api.ops import recipes as ops


class LoadBody(BaseModel):
    path: str = Field(..., description="Recipe JSON on the Glados PC (see GET /recipes/examples).")


class RunBody(BaseModel):
    mode: Literal["full", "init", "scoring", "acquire"] = Field(
        "full", description="full = init, then scoring + acquisition at every position; "
                            "init/scoring/acquire = only that region, at the current position.")


class VariableBody(BaseModel):
    value: Any
    importance: str | None = None


def router(ctx, settings):
    r = APIRouter(tags=["recipes"])

    @r.get("/recipes/examples")
    def examples():
        """The example recipes bundled with Glados (paths usable with /recipes/load)."""
        return ops.list_examples(ctx)

    @r.post("/recipes/load")
    def load(body: LoadBody):
        """Validate and load a recipe into the Autonomous dock (replaces the current graph)."""
        return ops.load(ctx, body.path)

    @r.post("/recipes/run")
    def run(body: RunBody | None = None):
        """Start a run. Progress: `recipe.*` events. Positions come from the dock's position list."""
        return ops.run(ctx, (body or RunBody()).mode)

    @r.post("/recipes/stop")
    def stop():
        """Interrupt the run (cancels a running acquisition too)."""
        return ops.stop(ctx)

    @r.get("/recipes/state")
    def state():
        """Run flags, position, and every node's status."""
        return ops.state(ctx)

    @r.get("/recipes/variables")
    def variables():
        """Global variables (what recipe nodes read and write)."""
        return ops.get_variables(ctx)

    @r.get("/recipes/variables/{name}")
    def variable(name: str):
        return ops.get_variable(ctx, name)

    @r.put("/recipes/variables/{name}")
    def set_variable(name: str, body: VariableBody):
        """Create or overwrite a global variable."""
        return ops.set_variable(ctx, name, body.value, body.importance)

    @r.get("/recipes/core-variables")
    def core_variables():
        """The hardware snapshot recipes see (refreshed after every node)."""
        return ops.get_core_variables(ctx)

    return r
