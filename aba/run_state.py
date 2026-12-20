"""Run state, item transitions, and the agents' status lines (orchestrator)."""

import os
import re
import tempfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from pydantic import BaseModel, ConfigDict
from typing import Literal

from aba.plan import FINAL_ITEM_ID, STATE_FILE, BuiltWork, Plan
from aba.policy_gate import Role


# --- run state ---
# The run's durable state, kept in the target repo so a run can resume after any interruption.



class ItemStatus(StrEnum):
    PENDING = "pending"
    CODING = "coding"
    REVIEW = "review"
    QA = "qa"
    TEST_REVIEW = "test_review"  # QA changed tests of finished items; a reviewer judges whether it should have
    DONE = "done"
    BLOCKED = "blocked"


class ItemState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ItemStatus = ItemStatus.PENDING
    round: int = 0
    step_attempts: int = 0
    # QA's attempts in this round whose only fault was in the tests; not step failures, which block.
    test_rejections: int = 0
    base_commit: str | None = None
    blocked_reason: str | None = None
    # Set by `aba unblock`: the archived BLOCKED.md (with the user's guidance), given to agents.
    guidance_path: str | None = None
    unblock_count: int = 0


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
    # The items added to a finished app that this run builds; empty for an app's first build.
    feature_items: tuple[str, ...] = ()
    needs_baseline_check: bool = False
    previous_run_id: str | None = None  # whose reports are archived when a feature's run starts
    built: BuiltWork = BuiltWork()
    # Every acceptance test of the finished items, by name, so none can disappear unnoticed.
    known_tests: tuple[str, ...] = ()


def new_run_state(plan: Plan, run_id: str) -> RunState:
    """Every planned item, then `final` (the final pass), all pending."""
    items = {item.id: ItemState() for item in plan.items}
    return RunState(run_id=run_id, items={**items, FINAL_ITEM_ID: ItemState()})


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
    QA_PASSED_OLD_TESTS_CHANGED = "qa_passed_old_tests_changed"
    QA_TESTS_REJECTED = "qa_tests_rejected"
    STEP_FAILED = "step_failed"
    FINAL_CHECK_PASSED = "final_check_passed"
    FINAL_CHECK_FAILED = "final_check_failed"


class RunBlocked(RuntimeError):
    def __init__(self, item_id: str, reason: str):
        super().__init__(f"item {item_id} is blocked: {reason}")
        self.item_id = item_id
        self.reason = reason


@dataclass(frozen=True)
class NextStep:
    item_id: str
    role: Role
    # The driver's own final check (no agent); it takes QA's place in the final item.
    is_final_check: bool = False
    is_test_review: bool = False

    @property
    def name(self) -> str:
        return "test-review" if self.is_test_review else str(self.role)


_ROLE_FOR_STATUS = {
    ItemStatus.PENDING: Role.CODER,
    ItemStatus.CODING: Role.CODER,
    ItemStatus.REVIEW: Role.REVIEWER,
    ItemStatus.QA: Role.QA,
    ItemStatus.TEST_REVIEW: Role.REVIEWER,
}
_ACTIVE = frozenset({ItemStatus.CODING, ItemStatus.REVIEW, ItemStatus.QA, ItemStatus.TEST_REVIEW})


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
        return NextStep(item.id, _ROLE_FOR_STATUS[item_state.status],
                        is_test_review=item_state.status is ItemStatus.TEST_REVIEW)
    final = state.items[FINAL_ITEM_ID]
    if final.status is ItemStatus.DONE:
        return None
    if final.status in (ItemStatus.PENDING, ItemStatus.QA):
        return NextStep(FINAL_ITEM_ID, Role.QA, is_final_check=True)
    return NextStep(FINAL_ITEM_ID, _ROLE_FOR_STATUS[final.status])


def start_item(state: RunState, item_id: str, base_commit: str) -> RunState:
    """Move a PENDING item into its first coding round."""
    current = state.items[item_id]
    if current.status is not ItemStatus.PENDING:
        raise ValueError(f"item {item_id} is {current.status}, not pending")
    started = current.model_copy(update={"status": ItemStatus.CODING, "round": 1, "base_commit": base_commit})
    return _with_item(state, item_id, started)


def apply_outcome(state: RunState, item_id: str, outcome: Outcome, reason: str = "") -> RunState:
    current = state.items[item_id]
    # The final check runs while `final` is still pending, so its step failures apply there too.
    final_check_failed_to_run = (
        item_id == FINAL_ITEM_ID and current.status is ItemStatus.PENDING and outcome is Outcome.STEP_FAILED
    )
    if current.status not in _ACTIVE and not final_check_failed_to_run:
        raise ValueError(f"item {item_id} is {current.status}; no outcome applies")
    return _with_item(state, item_id, _transition(current, outcome, reason))


def apply_final_check(state: RunState, passed: bool, head: str) -> RunState:
    """The final check's verdict. The first check (from PENDING) costs no round: passing ends the
    run, failing starts round 1 with the coder. Later checks (from QA) end a round like QA does."""
    current = state.items[FINAL_ITEM_ID]
    if current.status is ItemStatus.PENDING:
        if passed:
            updated = current.model_copy(update={"status": ItemStatus.DONE, "step_attempts": 0})
        else:
            updated = current.model_copy(
                update={"status": ItemStatus.CODING, "round": 1, "step_attempts": 0, "base_commit": head}
            )
        return _with_item(state, FINAL_ITEM_ID, updated)
    if current.status is ItemStatus.QA:
        outcome = Outcome.QA_PASSED if passed else Outcome.QA_FAILED
        return _with_item(state, FINAL_ITEM_ID, _transition(current, outcome, ""))
    raise ValueError(f"the final check doesn't apply while final is {current.status}")


def _transition(current: ItemState, outcome: Outcome, reason: str) -> ItemState:
    status = current.status

    if outcome is Outcome.STEP_FAILED:
        attempts = current.step_attempts + 1
        if attempts >= MAX_STEP_ATTEMPTS:
            return _blocked(current, f"step failed {MAX_STEP_ATTEMPTS} times: {reason}")
        return current.model_copy(update={"step_attempts": attempts})

    if outcome is Outcome.NEEDS_HUMAN:
        return _blocked(current, f"needs human: {reason}")

    if status is ItemStatus.QA and outcome is Outcome.QA_TESTS_REJECTED:
        # The app works; only QA can fix its own tests, so it tries again before a round is spent.
        if current.test_rejections + 1 < MAX_STEP_ATTEMPTS:
            return current.model_copy(update={"test_rejections": current.test_rejections + 1, "step_attempts": 0})
        outcome = Outcome.QA_FAILED

    allowed = {
        (ItemStatus.CODING, Outcome.CODER_READY): ItemStatus.REVIEW,
        (ItemStatus.REVIEW, Outcome.REVIEW_PASSED): ItemStatus.QA,
        (ItemStatus.QA, Outcome.QA_PASSED): ItemStatus.DONE,
        (ItemStatus.QA, Outcome.QA_PASSED_OLD_TESTS_CHANGED): ItemStatus.TEST_REVIEW,
        (ItemStatus.TEST_REVIEW, Outcome.REVIEW_PASSED): ItemStatus.DONE,
    }
    if (status, outcome) in allowed:
        return current.model_copy(update={"status": allowed[(status, outcome)], "step_attempts": 0, "test_rejections": 0})

    failures = {
        (ItemStatus.CODING, Outcome.UNIT_GATE_FAILED),
        (ItemStatus.REVIEW, Outcome.REVIEW_FAILED),
        (ItemStatus.QA, Outcome.QA_FAILED),
        (ItemStatus.TEST_REVIEW, Outcome.REVIEW_FAILED),
    }
    if (status, outcome) in failures:
        if current.round >= MAX_ROUNDS:
            return _blocked(current, ROUND_LIMIT_REASON)
        return current.model_copy(
            update={"status": ItemStatus.CODING, "round": current.round + 1, "step_attempts": 0, "test_rejections": 0}
        )

    raise ValueError(f"no transition from {status} on {outcome}")


def unblock_item(state: RunState, item_id: str, guidance_path: str | None) -> RunState:
    """The user's explicit go-ahead after a block: the item gets a fresh 3 rounds. `final` always
    goes back to the driver's check first (no agent): it picks up any fix the user committed and
    gives the coder fresh findings, since the old ones are archived."""
    current = state.items[item_id]
    if current.status is not ItemStatus.BLOCKED:
        raise ValueError(f"item {item_id} is {current.status}, not blocked")
    restart = (
        {"status": ItemStatus.PENDING, "round": 0} if item_id == FINAL_ITEM_ID
        else {"status": ItemStatus.CODING, "round": 1}
    )
    updated = current.model_copy(update={
        **restart, "step_attempts": 0, "test_rejections": 0, "blocked_reason": None, "guidance_path": guidance_path,
        "unblock_count": current.unblock_count + 1,
    })
    return _with_item(state, item_id, updated)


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
