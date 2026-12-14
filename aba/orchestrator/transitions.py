"""Pure item-status transitions (the State pattern as a table). No I/O."""

from dataclasses import dataclass
from enum import StrEnum

from aba.orchestrator.plan_model import Plan
from aba.orchestrator.run_state import ItemState, ItemStatus, RunState
from aba.policy_gate.roles import Role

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
