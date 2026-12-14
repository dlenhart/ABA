"""Loads `aba/plan.yaml` and ties the user's approval to the plan's exact content."""

import hashlib
import json
from pathlib import Path

import yaml
from pydantic import ValidationError

from aba.orchestrator.plan_model import Plan, PlanInvalid

PLAN_FILE = Path("aba/plan.yaml")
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
    """Hash of the plan (without its approval block) and every planning document."""
    document = read_plan_document(repo_root)
    document.pop("approved", None)
    digest = hashlib.sha256()
    digest.update(json.dumps(document, sort_keys=True, separators=(",", ":"), default=str).encode())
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
