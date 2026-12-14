"""The run's durable state, kept in the target repo so a run can resume after any interruption."""

import os
import tempfile
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from aba.orchestrator.plan_model import Plan
from aba.policy_gate.roles import Role

STATE_FILE = Path("aba/state.json")


class ItemStatus(StrEnum):
    PENDING = "pending"
    CODING = "coding"
    REVIEW = "review"
    QA = "qa"
    DONE = "done"
    BLOCKED = "blocked"


class ItemState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ItemStatus = ItemStatus.PENDING
    round: int = 0
    step_attempts: int = 0
    base_commit: str | None = None
    blocked_reason: str | None = None


class StepMarker(BaseModel):
    """Set while a step runs; finding it on startup means that step was cut off."""

    model_config = ConfigDict(extra="forbid")

    item_id: str
    round: int
    role: Role


class RunState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    run_id: str
    items: dict[str, ItemState]
    in_progress: StepMarker | None = None


def new_run_state(plan: Plan, run_id: str) -> RunState:
    return RunState(run_id=run_id, items={item.id: ItemState() for item in plan.items})


def load_run_state(repo_root: Path) -> RunState | None:
    path = repo_root / STATE_FILE
    if not path.exists():
        return None
    return RunState.model_validate_json(path.read_text(encoding="utf-8"))


def save_run_state(repo_root: Path, state: RunState) -> None:
    """Write atomically: a crash mid-write leaves the previous state intact."""
    path = repo_root / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=".state-", suffix=".json")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as temporary_file:
            temporary_file.write(state.model_dump_json(indent=2))
        os.replace(temporary_name, path)
    except BaseException:
        Path(temporary_name).unlink(missing_ok=True)
        raise
