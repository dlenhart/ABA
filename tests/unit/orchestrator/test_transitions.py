import pytest

from aba.orchestrator.plan_loader import load_plan
from aba.orchestrator.run_state import ItemStatus, new_run_state
from aba.orchestrator.transitions import (
    MAX_ROUNDS,
    MAX_STEP_ATTEMPTS,
    NextStep,
    Outcome,
    RunBlocked,
    apply_outcome,
    next_step,
    start_item,
)
from aba.policy_gate.roles import Role
from tests.plan_fixtures import copy_valid_plan_repo


@pytest.fixture()
def plan(tmp_path):
    return load_plan(copy_valid_plan_repo(tmp_path / "repo", with_git=False))


@pytest.fixture()
def coding(plan):
    return start_item(new_run_state(plan, "run1"), "I1", "abc123")


def status(state, item_id="I1"):
    return state.items[item_id].status


def test_start_item_enters_round_one(coding):
    item = coding.items["I1"]
    assert (item.status, item.round, item.base_commit) == (ItemStatus.CODING, 1, "abc123")


def test_happy_path_rows(coding):
    state = apply_outcome(coding, "I1", Outcome.CODER_READY)
    assert status(state) is ItemStatus.REVIEW
    state = apply_outcome(state, "I1", Outcome.REVIEW_PASSED)
    assert status(state) is ItemStatus.QA
    state = apply_outcome(state, "I1", Outcome.QA_PASSED)
    assert status(state) is ItemStatus.DONE


@pytest.mark.parametrize("setup, failure", [
    ([], Outcome.UNIT_GATE_FAILED),
    ([Outcome.CODER_READY], Outcome.REVIEW_FAILED),
    ([Outcome.CODER_READY, Outcome.REVIEW_PASSED], Outcome.QA_FAILED),
])
def test_failure_returns_to_coding_next_round(coding, setup, failure):
    state = coding
    for outcome in setup:
        state = apply_outcome(state, "I1", outcome)
    state = apply_outcome(state, "I1", failure)
    assert (status(state), state.items["I1"].round) == (ItemStatus.CODING, 2)


def test_rounds_never_exceed_three(coding):
    state = coding
    for _ in range(MAX_ROUNDS - 1):
        state = apply_outcome(apply_outcome(state, "I1", Outcome.CODER_READY), "I1", Outcome.REVIEW_FAILED)
    assert state.items["I1"].round == MAX_ROUNDS
    state = apply_outcome(apply_outcome(state, "I1", Outcome.CODER_READY), "I1", Outcome.REVIEW_FAILED)
    assert status(state) is ItemStatus.BLOCKED
    assert state.items["I1"].blocked_reason == "round limit"
    assert state.items["I1"].round == MAX_ROUNDS


def test_needs_human_blocks(coding):
    state = apply_outcome(coding, "I1", Outcome.NEEDS_HUMAN, "needs a Stripe key")
    assert status(state) is ItemStatus.BLOCKED
    assert "Stripe" in state.items["I1"].blocked_reason


def test_step_failures_do_not_consume_rounds(coding):
    state = apply_outcome(coding, "I1", Outcome.STEP_FAILED, "timeout")
    assert (status(state), state.items["I1"].round, state.items["I1"].step_attempts) == (ItemStatus.CODING, 1, 1)


def test_step_failure_blocks_on_third_attempt(coding):
    state = coding
    for _ in range(MAX_STEP_ATTEMPTS):
        state = apply_outcome(state, "I1", Outcome.STEP_FAILED, "unreadable")
    assert status(state) is ItemStatus.BLOCKED
    assert "step failed 3 times: unreadable" == state.items["I1"].blocked_reason


def test_success_resets_step_attempts(coding):
    state = apply_outcome(coding, "I1", Outcome.STEP_FAILED, "x")
    state = apply_outcome(state, "I1", Outcome.CODER_READY)
    assert state.items["I1"].step_attempts == 0


def test_invalid_transition_raises(coding):
    with pytest.raises(ValueError):
        apply_outcome(coding, "I1", Outcome.QA_PASSED)


def test_outcome_on_pending_item_raises(plan):
    with pytest.raises(ValueError):
        apply_outcome(new_run_state(plan, "r"), "I1", Outcome.CODER_READY)


def test_next_step_starts_with_first_item(plan):
    assert next_step(new_run_state(plan, "r"), plan) == NextStep("I1", Role.CODER)


def test_next_step_respects_dependencies_and_roles(coding, plan):
    state = apply_outcome(coding, "I1", Outcome.CODER_READY)
    assert next_step(state, plan) == NextStep("I1", Role.REVIEWER)
    state = apply_outcome(state, "I1", Outcome.REVIEW_PASSED)
    assert next_step(state, plan) == NextStep("I1", Role.QA)
    state = apply_outcome(state, "I1", Outcome.QA_PASSED)
    assert next_step(state, plan) == NextStep("I2", Role.CODER)


def test_next_step_none_when_all_done(plan):
    state = new_run_state(plan, "r")
    for item_id in ("I1", "I2"):
        state = start_item(state, item_id, "c")
        for outcome in (Outcome.CODER_READY, Outcome.REVIEW_PASSED, Outcome.QA_PASSED):
            state = apply_outcome(state, item_id, outcome)
    assert next_step(state, plan) is None


def test_next_step_raises_when_blocked(coding, plan):
    state = apply_outcome(coding, "I1", Outcome.NEEDS_HUMAN, "key")
    with pytest.raises(RunBlocked) as raised:
        next_step(state, plan)
    assert raised.value.item_id == "I1"
