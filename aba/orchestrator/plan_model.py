"""The approved plan: what to build, in what order, and how to prove it works.

This is the contract between the planning skill (which writes `aba/plan.yaml`) and the orchestrator.
Run `uv run python -m aba.orchestrator.plan_model` to regenerate `schema/plan.schema.json`.
"""

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

SUPPORTED_TOOLCHAINS: tuple[str, ...] = ("node", "python", "go", "rust", "dotnet")
IDENTIFIER_PATTERN = r"^[A-Za-z][A-Za-z0-9_-]{0,39}$"
RESERVED_ITEM_IDS = frozenset({"final"})
_TOOLCHAIN_PATTERN = re.compile(rf"^({'|'.join(SUPPORTED_TOOLCHAINS)})@[0-9][0-9.]*$")
_IDENTIFIER = re.compile(IDENTIFIER_PATTERN)


class PlanInvalid(ValueError):
    """Raised when a plan document breaks the contract."""


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Approval(_Frozen):
    by: str
    at: datetime
    plan_hash: str


class Service(_Frozen):
    name: Literal["postgres", "redis"]
    version: str


class RunCommands(_Frozen):
    """Shell commands run inside the workbench. Test commands must write JUnit XML to $ABA_REPORT_PATH."""

    install: str
    build: str
    start: str
    stop: str
    unit_tests: str
    acceptance_tests: str


class Item(_Frozen):
    id: str
    title: str
    description: str
    depends_on: tuple[str, ...] = ()
    acceptance: tuple[str, ...]


class Scenario(_Frozen):
    id: str
    description: str
    steps: tuple[str, ...]
    expected: str


class Plan(_Frozen):
    """A validated plan. Construction fails with `PlanInvalid` on any broken rule."""

    schema_version: Literal[1]
    approved: Approval | None = None
    app_kind: Literal["web", "cli", "api"]
    toolchains: tuple[str, ...]
    services: tuple[Service, ...] = ()
    run: RunCommands
    items: tuple[Item, ...]
    scenarios: tuple[Scenario, ...]

    @field_validator("toolchains")
    @classmethod
    def _toolchains_supported(cls, toolchains: tuple[str, ...]) -> tuple[str, ...]:
        for toolchain in toolchains:
            if not _TOOLCHAIN_PATTERN.fullmatch(toolchain):
                raise PlanInvalid(
                    f"toolchain {toolchain!r} must be <name>@<version> with name in {SUPPORTED_TOOLCHAINS}"
                )
        return toolchains

    @model_validator(mode="after")
    def _consistent(self) -> "Plan":
        if not self.items:
            raise PlanInvalid("plan has no items")
        item_ids = [item.id for item in self.items]
        scenario_ids = [scenario.id for scenario in self.scenarios]
        for identifier in item_ids + scenario_ids:
            if not _IDENTIFIER.fullmatch(identifier):
                raise PlanInvalid(f"id {identifier!r} must match {IDENTIFIER_PATTERN}")
        _require_unique(item_ids, "item")
        _require_unique(scenario_ids, "scenario")
        _require_unique([service.name for service in self.services], "service")
        for reserved in RESERVED_ITEM_IDS & set(item_ids):
            raise PlanInvalid(f"item id {reserved!r} is reserved")

        owners: dict[str, str] = {}
        for item in self.items:
            if not item.acceptance:
                raise PlanInvalid(f"item {item.id} has no acceptance scenarios")
            for dependency in item.depends_on:
                if dependency not in item_ids:
                    raise PlanInvalid(f"item {item.id} depends on unknown item {dependency!r}")
            for scenario_id in item.acceptance:
                if scenario_id not in scenario_ids:
                    raise PlanInvalid(f"item {item.id} names unknown scenario {scenario_id!r}")
                if scenario_id in owners:
                    raise PlanInvalid(
                        f"scenario {scenario_id} is owned by both {owners[scenario_id]} and {item.id}"
                    )
                owners[scenario_id] = item.id
        for scenario_id in scenario_ids:
            if scenario_id not in owners:
                raise PlanInvalid(f"scenario {scenario_id} is not owned by any item")
        self.items_in_dependency_order()  # raises on cycles
        return self

    def item(self, item_id: str) -> Item:
        for item in self.items:
            if item.id == item_id:
                return item
        raise KeyError(f"no item {item_id!r}")

    def scenarios_for(self, item_id: str) -> tuple[Scenario, ...]:
        owned = set(self.item(item_id).acceptance)
        return tuple(scenario for scenario in self.scenarios if scenario.id in owned)

    def items_in_dependency_order(self) -> tuple[Item, ...]:
        """Topological order; among items whose dependencies are met, plan order wins."""
        ordered: list[Item] = []
        placed: set[str] = set()
        remaining = list(self.items)
        while remaining:
            ready = next(
                (item for item in remaining if set(item.depends_on) <= placed), None
            )
            if ready is None:
                cycle = ", ".join(item.id for item in remaining)
                raise PlanInvalid(f"dependency cycle among items: {cycle}")
            ordered.append(ready)
            placed.add(ready.id)
            remaining.remove(ready)
        return tuple(ordered)


def _require_unique(values: list[str], kind: str) -> None:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise PlanInvalid(f"duplicate {kind} {value!r}")
        seen.add(value)


SCHEMA_PATH = Path(__file__).parents[2] / "schema" / "plan.schema.json"


def render_schema() -> str:
    return json.dumps(Plan.model_json_schema(), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    SCHEMA_PATH.write_text(render_schema(), encoding="utf-8")
    print(f"wrote {SCHEMA_PATH}")
