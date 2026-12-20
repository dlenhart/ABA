"""The approved plan: its model, loading, and the approval fingerprint (orchestrator)."""

import hashlib
import json
import re
import yaml
from datetime import datetime
from pathlib import Path, PurePosixPath
from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, ValidationError, field_validator, model_validator
from typing import Annotated, Literal, Protocol


# --- plan model ---
# The approved plan: what to build, in what order, and how to prove it works.
#
# This is the contract between the planning skill (which writes `aba/plan.yaml`) and the orchestrator.
# Run `uv run python -m aba.plan` to regenerate `schema/plan.schema.json`.

IDENTIFIER_PATTERN = r"^[A-Za-z][A-Za-z0-9_-]{0,39}$"
# The synthetic item the driver adds after every planned item is done (the final pass).
FINAL_ITEM_ID = "final"
RESERVED_ITEM_IDS = frozenset({FINAL_ITEM_ID})
_IDENTIFIER = re.compile(IDENTIFIER_PATTERN)


class PlanInvalid(ValueError):
    """Raised when a plan document breaks the contract."""


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Approval(_Frozen):
    by: str
    at: datetime
    plan_hash: str


BUILT_IN_SERVICE_VARIABLES = {"postgres": "DATABASE_URL", "redis": "REDIS_URL"}
# The workbench's own container is named like a service would be.
_RESERVED_SERVICE_NAMES = frozenset({*BUILT_IN_SERVICE_VARIABLES, "workbench"})
SERVICE_PLACEHOLDERS = frozenset({"password", "admin_password", "host", "port"})
_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_PLACEHOLDER_LIKE = re.compile(r"\{\s*[\w-]+\s*\}")  # also the near misses: `{ password }`, `{admin-password}`
# Variables that decide how the workbench, its tools, or ABA's gates run. A service may not set them.
_WORKBENCH_VARIABLES = re.compile(
    r"^(ABA_\w*|PLAYWRIGHT_\w*|PYTEST_\w*|PYTHON\w*|NODE_\w*|NPM_\w*|LD_\w*|GIT_\w*|JAVA_\w*|JDK_\w*|\w*_PROXY|CI|PATH|HOME|SHELL|USER|ENV|BASH_ENV|IFS|PORT|HOST)$"
)
EnvironmentName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_.-]*$")]
ConnectionVariable = Annotated[str, Field(pattern=r"^[A-Z_][A-Z0-9_]*$")]


class Service(_Frozen):
    """A service ABA knows how to run: only its version is the plan's choice."""

    name: Literal["postgres", "redis"]
    version: str

    @field_validator("name", mode="before")
    @classmethod
    def _point_to_described_services(cls, name: object) -> object:
        if not isinstance(name, str) or name not in BUILT_IN_SERVICE_VARIABLES:
            raise ValueError(f"{name!r} isn't built in (postgres and redis are): describe it with `image`, `port`, "
                             "and `connection`")
        return name

    @model_validator(mode="after")
    def _postgres_version_starts_with_its_number(self) -> "Service":
        if self.name == "postgres" and not re.match(r"\d+", self.version):
            raise ValueError(f"postgres version {self.version!r} must start with a number, such as \"16\"")
        return self

    @property
    def connection_variables(self) -> tuple[str, ...]:
        return (BUILT_IN_SERVICE_VARIABLES[self.name],)


class DescribedService(_Frozen):
    """Any other database or service, described by the plan: which Docker image to run, and how the app
    reaches it. Text values may use {password}, {admin_password}, {host}, and {port}; ABA fills them in."""

    name: str = Field(pattern=r"^[a-z][a-z0-9-]{0,29}$")
    image: str = Field(pattern=r"^[a-z0-9][A-Za-z0-9._:/@-]*$")
    port: int = Field(ge=1, le=65535)
    data: str | None = None
    environment: dict[EnvironmentName, str] = {}
    command: tuple[str, ...] = ()
    health: tuple[str, ...] = ()
    connection: dict[ConnectionVariable, str] = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def _name_is_free(cls, name: str) -> str:
        if name in _RESERVED_SERVICE_NAMES or name.startswith("trial"):  # trial: see `try_services`
            raise ValueError(f"{name!r} is taken: give a described service another name")
        return name

    @field_validator("image")
    @classmethod
    def _image_names_a_version(cls, image: str) -> str:
        tag = image.rpartition("/")[2].partition(":")[2]
        if not re.search(r"@sha256:[0-9a-f]{64}$", image) and ("@" in image or tag in ("", "latest")):
            raise ValueError(f"{image!r} needs a version tag other than `latest`, so every build uses the same one")
        return image

    @field_validator("data")
    @classmethod
    def _data_is_a_folder_in_the_container(cls, data: str | None) -> str | None:
        if data is None:
            return None
        path = PurePosixPath(data)
        if not path.is_absolute() or len(path.parts) < 2 or ".." in path.parts or re.search(r"[:,\s]", data):
            raise ValueError(f"{data!r} must be the full path of a folder inside the container")
        return data

    @field_validator("connection")
    @classmethod
    def _connection_leaves_the_workbench_alone(cls, connection: dict[str, str]) -> dict[str, str]:
        for variable in connection:
            if _WORKBENCH_VARIABLES.match(variable):
                raise ValueError(f"{variable} is used by the workbench: choose another variable")
        return connection

    @model_validator(mode="after")
    def _uses_known_placeholders(self) -> "DescribedService":
        texts = (*self.environment.values(), *self.command, *self.health, *self.connection.values())
        known = {f"{{{name}}}" for name in SERVICE_PLACEHOLDERS}
        unknown = {found for text in texts for found in _PLACEHOLDER_LIKE.findall(text)} - known
        if unknown:
            raise ValueError(f"unknown placeholder {sorted(unknown)[0]}: ABA fills in "
                             + ", ".join(f"{{{name}}}" for name in sorted(SERVICE_PLACEHOLDERS)))
        return self

    @property
    def connection_variables(self) -> tuple[str, ...]:
        return tuple(self.connection)


def fill_placeholders(text: str, values: dict[str, str]) -> str:
    return _PLACEHOLDER.sub(lambda match: values[match.group(1)], text)


def _service_kind(service: object) -> str:
    is_described = "image" in service if isinstance(service, dict) else isinstance(service, DescribedService)
    return "described" if is_described else "built-in"


AnyService = Annotated[
    Annotated[Service, Tag("built-in")] | Annotated[DescribedService, Tag("described")], Discriminator(_service_kind)
]


class Package(_Frozen):
    """Which `docker-compose.yml` service is the app, and the port it listens on inside the stack.
    The final pass reaches the packaged app by its container's IP address and this port (ABA_APP_URL)."""

    service: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    port: int = Field(ge=1, le=65535)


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
    # Finished scenarios, owned by items this one depends on, whose expected result it changes.
    changes: tuple[str, ...] = ()
    # Finished scenarios that no longer apply once this item is built. They stay in the plan as history.
    removes: tuple[str, ...] = ()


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
    services: tuple[AnyService, ...] = ()
    package: Package | None = None
    run: RunCommands
    items: tuple[Item, ...]
    scenarios: tuple[Scenario, ...]

    @model_validator(mode="after")
    def _consistent(self) -> "Plan":
        if not self.items:
            raise PlanInvalid("plan has no items")
        if self.app_kind in ("web", "api") and self.package is None:
            raise PlanInvalid(f"a {self.app_kind} plan needs `package` (the compose service and port of the app)")
        item_ids = [item.id for item in self.items]
        scenario_ids = [scenario.id for scenario in self.scenarios]
        for identifier in item_ids + scenario_ids:
            if not _IDENTIFIER.fullmatch(identifier):
                raise PlanInvalid(f"id {identifier!r} must match {IDENTIFIER_PATTERN}")
        _require_unique(item_ids, "item")
        _require_unique(scenario_ids, "scenario")
        _require_unique([service.name for service in self.services], "service")
        _require_unique([variable for service in self.services for variable in service.connection_variables],
                        "connection variable")
        for reserved in RESERVED_ITEM_IDS & set(item_ids):
            raise PlanInvalid(f"item id {reserved!r} is reserved")

        owners: dict[str, str] = {}
        for item in self.items:
            if not item.acceptance and item.removes:
                raise PlanInvalid(f"item {item.id} removes something, so it needs a scenario of its own showing it's gone")
            if not item.acceptance and not item.changes:
                raise PlanInvalid(f"item {item.id} has no acceptance scenarios and changes none")
            for scenario_id in set(item.changes) & set(item.removes):
                raise PlanInvalid(f"item {item.id} both changes and removes {scenario_id}")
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
        removed_by: dict[str, str] = {}
        for item in self.items_in_dependency_order():
            for verb, scenario_id in [("changes", s) for s in item.changes] + [("removes", s) for s in item.removes]:
                if scenario_id not in owners:
                    raise PlanInvalid(f"item {item.id} {verb} unknown scenario {scenario_id!r}")
                if owners[scenario_id] not in self._dependencies_of(item):
                    raise PlanInvalid(f"item {item.id} {verb} {scenario_id}, so it must depend on its owner, "
                                      f"{owners[scenario_id]}")
                if scenario_id in removed_by:
                    raise PlanInvalid(f"item {item.id} {verb} {scenario_id}, which {removed_by[scenario_id]} removes")
                if verb == "removes":
                    removed_by[scenario_id] = item.id
        return self

    def removed_scenario_ids(self, item_ids: set[str] | None = None) -> set[str]:
        """Scenarios that no longer apply once the given items (default: all) are built."""
        return {scenario_id for item in self.items if item_ids is None or item.id in item_ids for scenario_id in item.removes}

    @property
    def lasting_scenarios(self) -> tuple[Scenario, ...]:
        """What the finished app must do: every scenario no item removes."""
        removed = self.removed_scenario_ids()
        return tuple(scenario for scenario in self.scenarios if scenario.id not in removed)

    def _dependencies_of(self, item: Item) -> set[str]:
        """Every item that is finished before this one starts, directly or through others."""
        found: set[str] = set()
        waiting = list(item.depends_on)
        while waiting:
            dependency = waiting.pop()
            if dependency not in found:
                found.add(dependency)
                waiting += self.item(dependency).depends_on
        return found

    def item(self, item_id: str) -> Item:
        for item in self.items:
            if item.id == item_id:
                return item
        raise KeyError(f"no item {item_id!r}")

    def scenario(self, scenario_id: str) -> Scenario:
        for scenario in self.scenarios:
            if scenario.id == scenario_id:
                return scenario
        raise KeyError(f"no scenario {scenario_id!r}")

    def owner_of(self, scenario_id: str) -> str:
        for item in self.items:
            if scenario_id in item.acceptance:
                return item.id
        raise KeyError(f"no item owns scenario {scenario_id!r}")

    def scenarios_for(self, item_id: str) -> tuple[Scenario, ...]:
        """What the item must make pass: its own scenarios, and the finished ones it changes."""
        item = self.item(item_id)
        wanted = {*item.acceptance, *item.changes}
        return tuple(scenario for scenario in self.scenarios if scenario.id in wanted)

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


class BuiltWork(_Frozen):
    """What ABA has built so far: each finished item, and each scenario's text as it was built. Kept in
    the run state, because the plan may have been edited, approved, or committed since."""

    items: dict[str, Item] = {}
    scenarios: dict[str, Scenario] = {}

    def with_item(self, plan: Plan, item_id: str) -> "BuiltWork":
        built = {scenario.id: scenario for scenario in plan.scenarios_for(item_id)}
        return BuiltWork(items={**self.items, item_id: plan.item(item_id)}, scenarios={**self.scenarios, **built})


def find_undeclared_changes(built: BuiltWork, current: Plan) -> list[str]:
    """What `current` alters about finished work without saying so. Nothing would build such a change, so
    it's refused."""
    current_items = {item.id: item for item in current.items}
    current_scenarios = {scenario.id: scenario for scenario in current.scenarios}
    declared = {scenario_id: item.id for item in current.items if item.id not in built.items for scenario_id in item.changes}
    findings = []
    for item_id, item in built.items.items():
        if item_id not in current_items:
            findings.append(f"item {item_id} is already built, so it can't be dropped from the plan")
            continue
        findings += [f"item {item_id} is already built, so its `{field}` can't change (it was "
                     f"[{', '.join(getattr(item, field))}]); use a new item"
                     for field in ("acceptance", "changes", "removes")
                     if set(getattr(current_items[item_id], field)) != set(getattr(item, field))]
    gone = {scenario_id for item in built.items.values() for scenario_id in item.removes}
    for scenario_id, scenario in built.scenarios.items():
        if scenario_id in gone:
            continue
        if scenario_id not in current_scenarios:
            findings.append(f"scenario {scenario_id} is already built, so it can't be dropped from the plan; to change what "
                            "the app does, edit its text and list it under `changes` of a new item; to take the feature "
                            "out, keep it and list it under `removes`")
        elif current_scenarios[scenario_id] != scenario and scenario_id not in declared:
            findings.append(f"scenario {scenario_id} is already built and its text changed, but no new item lists it: add "
                            f"`changes: [{scenario_id}]` to the item that changes it")
        elif current_scenarios[scenario_id] == scenario and scenario_id in declared:
            findings.append(f"item {declared[scenario_id]} lists {scenario_id} under `changes`, but the scenario's text is the "
                            "same as before: write what will be different, or take it off the list")
    return findings


def describe_declared_changes(built: BuiltWork, current: Plan) -> list[str]:
    """What the new items change about the finished app, for the user to read before approving."""
    new_items = [item for item in current.items if item.id not in built.items]
    removals = [f"{scenario_id} ({current.scenario(scenario_id).description}) goes away, by {item.id} {item.title}"
                for item in new_items for scenario_id in item.removes if scenario_id in built.scenarios]
    return removals + [
        f"{scenario_id} ({built.scenarios[scenario_id].description}), by {item.id} {item.title}\n"
        + "\n".join(_describe_difference(built.scenarios[scenario_id], current.scenario(scenario_id)))
        for item in new_items for scenario_id in item.changes if scenario_id in built.scenarios
    ]


def _describe_difference(before: Scenario, after: Scenario) -> list[str]:
    lines = []
    for field in ("description", "steps", "expected"):
        old, new = getattr(before, field), getattr(after, field)
        if old != new:
            old, new = (" / ".join(value) if isinstance(value, tuple) else " ".join(value.split()) for value in (old, new))
            lines += [f"  {field} today: {old}", f"  {field} after: {new}"]
    return lines


FINAL_ITEM_DESCRIPTION = """\
Every planned item is done. ABA's final check (a fresh checkout with install and build, the unit
tests, every acceptance scenario, a start/stop smoke test, the packaged run with docker compose,
and the output scan) found the problems listed in the findings below. Fix them in the app's code,
its Dockerfile, or its docker-compose.yml. The acceptance tests are frozen: make the app meet them,
don't work around them."""


def final_item(plan: Plan) -> Item:
    """The synthetic item for the final pass: it answers for every scenario in the plan."""
    return Item(
        id=FINAL_ITEM_ID, title="Final pass", description=FINAL_ITEM_DESCRIPTION,
        acceptance=tuple(scenario.id for scenario in plan.lasting_scenarios),
    )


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
STATE_FILE = Path("aba/state.json")  # the run state, committed with every step (see run_state.py)
# The app's workbench setup, written during planning and approved with the plan (see runtime.py).
WORKBENCH_DOCKERFILE = Path("aba/workbench.Dockerfile")
HASHED_DOCUMENT_DIRECTORIES: tuple[Path, ...] = (Path("docs/architecture"), Path("docs/product"))
# Everything the approval covers, as repo-relative paths (files and directories).
PLAN_PATHS: tuple[str, ...] = (
    PLAN_FILE.as_posix(), WORKBENCH_DOCKERFILE.as_posix(), *(d.as_posix() for d in HASHED_DOCUMENT_DIRECTORIES),
)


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
    return _parse_plan_text(path.read_text(encoding="utf-8"))


def _parse_plan_text(text: str) -> dict:
    try:
        document = yaml.load(text, Loader=_StrictLoader)
    except yaml.YAMLError as error:
        raise PlanInvalid(f"plan is not valid YAML: {error}") from error
    if not isinstance(document, dict):
        raise PlanInvalid("plan must be a YAML mapping")
    return document


class PlanFiles(Protocol):
    """Where the plan's files are read from: the working tree, or a commit (`aba.repository`)."""

    def read(self, relative_path: str) -> bytes | None:
        """The file's bytes, or None if it doesn't exist."""

    def list_under(self, directory: str) -> list[str]:
        """Repo-relative paths of every file under `directory` (none if it doesn't exist)."""


class WorkingTreeFiles:
    def __init__(self, repo_root: Path):
        self._repo_root = repo_root

    def read(self, relative_path: str) -> bytes | None:
        path = self._repo_root / relative_path
        return path.read_bytes() if path.is_file() else None

    def list_under(self, directory: str) -> list[str]:
        root = self._repo_root / directory
        if not root.is_dir():
            return []
        return [path.relative_to(self._repo_root).as_posix() for path in root.rglob("*") if path.is_file()]


def load_plan(repo_root: Path) -> Plan:
    return _validate_plan(read_plan_document(repo_root))


def parse_plan(text: str) -> Plan:
    """A plan from its YAML text, e.g. as it was in an earlier commit."""
    return _validate_plan(_parse_plan_text(text))


def _validate_plan(document: dict) -> Plan:
    try:
        return Plan.model_validate(document)
    except ValidationError as error:
        raise PlanInvalid(str(error)) from error


def compute_plan_hash(repo_root: Path, files: PlanFiles | None = None) -> str:
    """Hash of the plan (without its approval block), the app's workbench Dockerfile, and every
    planning document: approval covers all of them. `files` defaults to the working tree."""
    files = files or WorkingTreeFiles(repo_root)
    plan_bytes = files.read(PLAN_FILE.as_posix())
    if plan_bytes is None:
        raise PlanInvalid(f"no plan at {repo_root / PLAN_FILE}")
    document = _parse_plan_text(plan_bytes.decode("utf-8"))
    document.pop("approved", None)
    digest = hashlib.sha256()
    digest.update(json.dumps(document, sort_keys=True, separators=(",", ":"), default=str).encode())
    workbench_dockerfile = files.read(WORKBENCH_DOCKERFILE.as_posix())
    if workbench_dockerfile is not None:
        digest.update(b"\0" + WORKBENCH_DOCKERFILE.as_posix().encode() + b"\0")
        digest.update(workbench_dockerfile)
    for directory in HASHED_DOCUMENT_DIRECTORIES:
        # Path order (by component), as the hash has always used.
        for relative_path in sorted(files.list_under(directory.as_posix()), key=PurePosixPath):
            digest.update(b"\0" + relative_path.encode() + b"\0")
            digest.update(files.read(relative_path) or b"")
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


def stamp_approval(repo_root: Path, by: str, at: datetime) -> Approval:
    """Record the user's approval of the plan's current content in `aba/plan.yaml`.

    Only the top-level `approved:` block is replaced (or appended), so the user's comments and
    formatting elsewhere survive byte for byte.
    """
    path = repo_root / PLAN_FILE
    text = path.read_text(encoding="utf-8")
    load_plan(repo_root)  # refuse to stamp an invalid plan
    approval = Approval(by=by, at=at, plan_hash=compute_plan_hash(repo_root))
    block = (
        "approved:\n"
        f"  by: {json.dumps(approval.by)}\n"
        f"  at: {json.dumps(approval.at.isoformat())}\n"
        f"  plan_hash: {json.dumps(approval.plan_hash)}\n"
    )
    lines = text.splitlines(keepends=True)
    span = _top_level_key_span(text, "approved")
    if span is None:
        separator = "" if not lines or lines[-1].endswith("\n") else "\n"
        new_text = text + separator + block
    else:
        first, last = span
        new_text = "".join(lines[:first]) + block + "".join(lines[last:])
    path.write_text(new_text, encoding="utf-8")
    stamped = require_approved_plan(repo_root).approved
    if stamped != approval:
        raise PlanInvalid("the approval block did not read back as written")
    return approval


def _top_level_key_span(text: str, key: str) -> tuple[int, int] | None:
    """Line range [first, last) of a top-level key and its value, or None if absent."""
    root = yaml.compose(text, Loader=_StrictLoader)
    if not isinstance(root, yaml.MappingNode):
        raise PlanInvalid("plan must be a YAML mapping")
    for index, (key_node, value_node) in enumerate(root.value):
        if key_node.value != key:
            continue
        first = key_node.start_mark.line
        # Through the last line holding part of the value; comments after it stay.
        last = max(first + 1, *(_end_line(node) for node in _descendants(value_node)))
        return first, last
    return None


def _descendants(node: yaml.Node) -> list[yaml.Node]:
    if isinstance(node, yaml.MappingNode):
        return [node] + [d for pair in node.value for child in pair for d in _descendants(child)]
    if isinstance(node, yaml.SequenceNode):
        return [node] + [d for child in node.value for d in _descendants(child)]
    return [node]


def _end_line(node: yaml.Node) -> int:
    """Exclusive end line. Block collections end at the next token, so only scalars and flow
    collections (which end on their last character) are measured."""
    if isinstance(node, (yaml.MappingNode, yaml.SequenceNode)) and not node.flow_style:
        return 0
    return node.end_mark.line + (1 if node.end_mark.column > 0 else 0)


if __name__ == "__main__":
    SCHEMA_PATH.write_text(render_schema(), encoding="utf-8")
    print(f"wrote {SCHEMA_PATH}")
