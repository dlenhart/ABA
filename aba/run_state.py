"""Run state, item transitions, and the agents' status lines (orchestrator)."""

import os
import re
import tempfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from pydantic import BaseModel, ConfigDict
from typing import Literal

from aba.plan import Plan
from aba.policy_gate import Role


# --- run state ---
# The run's durable state, kept in the target repo so a run can resume after any interruption.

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


# --- transitions ---
# Pure item-status transitions (the State pattern as a table). No I/O.

MAX_ROUNDS = 3
MAX_STEP_ATTEMPTS = 3

ROUND_LIMIT_REASON = "round limit"


class Outcome(StrEnum):
    CODER_READY = "coder_ready"
    UNIT_GATE_FAILED = "unit_gate_failed"
    NEEDS_HUMAN = "needs_human"
    REVIEW_PASSED = "review_passed"
    REVIEW_FAILED = "review_failed"
    QA_PASSED = "qa_passed"
    QA_FAILED = "qa_failed"
    STEP_FAILED = "step_failed"


class RunBlocked(RuntimeError):
    def __init__(self, item_id: str, reason: str):
        super().__init__(f"item {item_id} is blocked: {reason}")
        self.item_id = item_id
        self.reason = reason


@dataclass(frozen=True)
class NextStep:
    item_id: str
    role: Role


_ROLE_FOR_STATUS = {
    ItemStatus.PENDING: Role.CODER,
    ItemStatus.CODING: Role.CODER,
    ItemStatus.REVIEW: Role.REVIEWER,
    ItemStatus.QA: Role.QA,
}
_ACTIVE = frozenset({ItemStatus.CODING, ItemStatus.REVIEW, ItemStatus.QA})


def next_step(state: RunState, plan: Plan) -> NextStep | None:
    """The next step to run, or None when every item is done."""
    for item_id, item_state in state.items.items():
        if item_state.status is ItemStatus.BLOCKED:
            raise RunBlocked(item_id, item_state.blocked_reason or "")
    for item in plan.items_in_dependency_order():
        item_state = state.items[item.id]
        if item_state.status is ItemStatus.DONE:
            continue
        unmet = [d for d in item.depends_on if state.items[d].status is not ItemStatus.DONE]
        if unmet:
            raise ValueError(f"item {item.id} is next but depends on unfinished {unmet}")
        return NextStep(item.id, _ROLE_FOR_STATUS[item_state.status])
    return None


def start_item(state: RunState, item_id: str, base_commit: str) -> RunState:
    """Move a PENDING item into its first coding round."""
    current = state.items[item_id]
    if current.status is not ItemStatus.PENDING:
        raise ValueError(f"item {item_id} is {current.status}, not pending")
    started = current.model_copy(update={"status": ItemStatus.CODING, "round": 1, "base_commit": base_commit})
    return _with_item(state, item_id, started)


def apply_outcome(state: RunState, item_id: str, outcome: Outcome, reason: str = "") -> RunState:
    current = state.items[item_id]
    if current.status not in _ACTIVE:
        raise ValueError(f"item {item_id} is {current.status}; no outcome applies")
    return _with_item(state, item_id, _transition(current, outcome, reason))


def _transition(current: ItemState, outcome: Outcome, reason: str) -> ItemState:
    status = current.status

    if outcome is Outcome.STEP_FAILED:
        attempts = current.step_attempts + 1
        if attempts >= MAX_STEP_ATTEMPTS:
            return _blocked(current, f"step failed {MAX_STEP_ATTEMPTS} times: {reason}")
        return current.model_copy(update={"step_attempts": attempts})

    if outcome is Outcome.NEEDS_HUMAN:
        return _blocked(current, f"needs human: {reason}")

    allowed = {
        (ItemStatus.CODING, Outcome.CODER_READY): ItemStatus.REVIEW,
        (ItemStatus.REVIEW, Outcome.REVIEW_PASSED): ItemStatus.QA,
        (ItemStatus.QA, Outcome.QA_PASSED): ItemStatus.DONE,
    }
    if (status, outcome) in allowed:
        return current.model_copy(update={"status": allowed[(status, outcome)], "step_attempts": 0})

    failures = {
        (ItemStatus.CODING, Outcome.UNIT_GATE_FAILED),
        (ItemStatus.REVIEW, Outcome.REVIEW_FAILED),
        (ItemStatus.QA, Outcome.QA_FAILED),
    }
    if (status, outcome) in failures:
        if current.round >= MAX_ROUNDS:
            return _blocked(current, ROUND_LIMIT_REASON)
        return current.model_copy(
            update={"status": ItemStatus.CODING, "round": current.round + 1, "step_attempts": 0}
        )

    raise ValueError(f"no transition from {status} on {outcome}")


def _blocked(current: ItemState, reason: str) -> ItemState:
    return current.model_copy(update={"status": ItemStatus.BLOCKED, "blocked_reason": reason, "step_attempts": 0})


def _with_item(state: RunState, item_id: str, item_state: ItemState) -> RunState:
    return state.model_copy(update={"items": {**state.items, item_id: item_state}})


# --- status lines ---
# Parses the status line each role must put on the first line of its final message.
#
# Status lines only say "done" or "I need the human"; verification gates decide results.

class StatusLineUnreadable(ValueError):
    """Raised when the first non-empty line isn't exactly a valid status line."""


@dataclass(frozen=True)
class CoderStatus:
    is_ready: bool
    needs_human_reason: str | None


class ReviewVerdict(StrEnum):
    SHIP = "SHIP"
    SHIP_WITH_FIXES = "SHIP WITH FIXES"
    DO_NOT_SHIP = "DO NOT SHIP"


class QaStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"


_NEEDS_HUMAN = re.compile(r"^STATUS: NEEDS_HUMAN (\S.*)$")
_DECISIONS_HEADING = re.compile(r"^## Decisions\s*$", re.MULTILINE)
_NEXT_HEADING = re.compile(r"^## ", re.MULTILINE)


def first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    raise StatusLineUnreadable("final message is empty")


def parse_coder_status(text: str) -> CoderStatus:
    line = first_line(text)
    if line == "STATUS: READY":
        return CoderStatus(is_ready=True, needs_human_reason=None)
    match = _NEEDS_HUMAN.fullmatch(line)
    if match:
        return CoderStatus(is_ready=False, needs_human_reason=match.group(1).strip())
    raise StatusLineUnreadable(f"not a coder status line: {line!r}")


def parse_review_verdict(text: str) -> ReviewVerdict:
    line = first_line(text)
    for verdict in ReviewVerdict:
        if line == f"VERDICT: {verdict.value}":
            return verdict
    raise StatusLineUnreadable(f"not a review verdict line: {line!r}")


def parse_qa_status(text: str) -> QaStatus:
    line = first_line(text)
    for status in QaStatus:
        if line == f"QA: {status.value}":
            return status
    raise StatusLineUnreadable(f"not a QA status line: {line!r}")


def extract_decisions(text: str) -> str | None:
    """Body of the `## Decisions` section, up to the next `## ` heading, or None if absent."""
    heading = _DECISIONS_HEADING.search(text)
    if heading is None:
        return None
    rest = text[heading.end():]
    next_heading = _NEXT_HEADING.search(rest)
    body = rest[: next_heading.start()] if next_heading else rest
    return body.strip() or None
