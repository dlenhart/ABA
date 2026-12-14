"""The approved plan: its model, loading, and the approval fingerprint (orchestrator)."""

import hashlib
import json
import re
import yaml
from datetime import datetime
from pathlib import Path
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator
from typing import Literal


# --- plan model ---
# The approved plan: what to build, in what order, and how to prove it works.
#
# This is the contract between the planning skill (which writes `aba/plan.yaml`) and the orchestrator.
# Run `uv run python -m aba.plan` to regenerate `schema/plan.schema.json`.

IDENTIFIER_PATTERN = r"^[A-Za-z][A-Za-z0-9_-]{0,39}$"
RESERVED_ITEM_IDS = frozenset({"final"})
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
    services: tuple[Service, ...] = ()
    run: RunCommands
    items: tuple[Item, ...]
    scenarios: tuple[Scenario, ...]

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


SCHEMA_PATH = Path(__file__).parents[1] / "schema" / "plan.schema.json"


def render_schema() -> str:
    return json.dumps(Plan.model_json_schema(), indent=2, sort_keys=True) + "\n"


# --- plan loader ---
# Loads `aba/plan.yaml` and ties the user's approval to the plan's exact content.

PLAN_FILE = Path("aba/plan.yaml")
# The app's workbench setup, written during planning and approved with the plan (see runtime.py).
WORKBENCH_DOCKERFILE = Path("aba/workbench.Dockerfile")
HASHED_DOCUMENT_DIRECTORIES: tuple[Path, ...] = (Path("docs/architecture"), Path("docs/product"))


class PlanNotApproved(RuntimeError):
    """Raised when the plan has no approval record."""


class PlanChangedSinceApproval(RuntimeError):
    """Raised when the plan or its documents changed after the user approved them."""


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses duplicate keys instead of silently keeping the last one."""


def _construct_mapping_without_duplicates(loader: _StrictLoader, node: yaml.MappingNode, deep: bool = False):
    keys: set = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in keys:
            raise PlanInvalid(f"duplicate key {key!r} at line {key_node.start_mark.line + 1}")
        keys.add(key)
    return loader.construct_mapping(node, deep=deep)


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping_without_duplicates
)


def read_plan_document(repo_root: Path) -> dict:
    path = repo_root / PLAN_FILE
    if not path.is_file():
        raise PlanInvalid(f"no plan at {path}")
    try:
        document = yaml.load(path.read_text(encoding="utf-8"), Loader=_StrictLoader)
    except yaml.YAMLError as error:
        raise PlanInvalid(f"plan is not valid YAML: {error}") from error
    if not isinstance(document, dict):
        raise PlanInvalid("plan must be a YAML mapping")
    return document


def load_plan(repo_root: Path) -> Plan:
    document = read_plan_document(repo_root)
    try:
        return Plan.model_validate(document)
    except ValidationError as error:
        raise PlanInvalid(str(error)) from error


def compute_plan_hash(repo_root: Path) -> str:
    """Hash of the plan (without its approval block), the app's workbench Dockerfile, and every
    planning document: approval covers all of them."""
    document = read_plan_document(repo_root)
    document.pop("approved", None)
    digest = hashlib.sha256()
    digest.update(json.dumps(document, sort_keys=True, separators=(",", ":"), default=str).encode())
    workbench_dockerfile = repo_root / WORKBENCH_DOCKERFILE
    if workbench_dockerfile.is_file():
        digest.update(b"\0" + WORKBENCH_DOCKERFILE.as_posix().encode() + b"\0")
        digest.update(workbench_dockerfile.read_bytes())
    for directory in HASHED_DOCUMENT_DIRECTORIES:
        root = repo_root / directory
        if not root.is_dir():
            continue
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            digest.update(b"\0" + path.relative_to(repo_root).as_posix().encode() + b"\0")
            digest.update(path.read_bytes())
    return f"sha256:{digest.hexdigest()}"


def require_approved_plan(repo_root: Path) -> Plan:
    plan = load_plan(repo_root)
    if plan.approved is None:
        raise PlanNotApproved(f"{repo_root / PLAN_FILE} has not been approved")
    current_hash = compute_plan_hash(repo_root)
    if plan.approved.plan_hash != current_hash:
        raise PlanChangedSinceApproval(
            f"plan changed since it was approved by {plan.approved.by} at {plan.approved.at}; re-approve it"
        )
    return plan


if __name__ == "__main__":
    SCHEMA_PATH.write_text(render_schema(), encoding="utf-8")
    print(f"wrote {SCHEMA_PATH}")
