import os
import pytest

from aba.plan import load_plan
from aba.policy_gate import Role
from aba.run_state import (
    ItemStatus,
    MAX_ROUNDS,
    MAX_STEP_ATTEMPTS,
    NextStep,
    Outcome,
    QaStatus,
    ReviewVerdict,
    RunBlocked,
    STATE_FILE,
    StatusLineUnreadable,
    StepMarker,
    apply_outcome,
    extract_decisions,
    load_run_state,
    new_run_state,
    next_step,
    parse_coder_status,
    parse_qa_status,
    parse_review_verdict,
    save_run_state,
    start_item,
)
from tests.helpers import copy_valid_plan_repo


# --- run state ---

@pytest.fixture()
def repo(tmp_path):
    return copy_valid_plan_repo(tmp_path / "repo", with_git=False)


def test_missing_state_is_none(repo):
    assert load_run_state(repo) is None


def test_state_round_trips_through_file(repo):
    state = new_run_state(load_plan(repo), "20261214-100000")
    state = state.model_copy(update={"in_progress": StepMarker(item_id="I1", round=1, role=Role.QA)})
    save_run_state(repo, state)
    assert load_run_state(repo) == state


def test_save_is_atomic(repo, monkeypatch):
    original = new_run_state(load_plan(repo), "first")
    save_run_state(repo, original)

    def failing_replace(source, destination):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError):
        save_run_state(repo, original.model_copy(update={"run_id": "second"}))
    monkeypatch.undo()
    assert load_run_state(repo).run_id == "first"
    assert [p.name for p in (repo / STATE_FILE).parent.iterdir() if p.name.startswith(".state-")] == []


# --- transitions ---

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


# --- status lines ---

def test_coder_ready():
    assert parse_coder_status("\n  STATUS: READY  \nDid the thing.").is_ready


def test_coder_needs_human():
    status = parse_coder_status("STATUS: NEEDS_HUMAN needs a Stripe API key\n")
    assert (status.is_ready, status.needs_human_reason) == (False, "needs a Stripe API key")


@pytest.mark.parametrize("line, verdict", [
    ("VERDICT: SHIP", ReviewVerdict.SHIP),
    ("VERDICT: SHIP WITH FIXES", ReviewVerdict.SHIP_WITH_FIXES),
    ("VERDICT: DO NOT SHIP", ReviewVerdict.DO_NOT_SHIP),
])
def test_review_verdicts(line, verdict):
    assert parse_review_verdict(line + "\n\nfindings") is verdict


def test_qa_statuses():
    assert parse_qa_status("QA: PASS") is QaStatus.PASS
    assert parse_qa_status("QA: FAIL\nS2 failed") is QaStatus.FAIL


def test_status_not_on_first_line_is_unreadable():
    with pytest.raises(StatusLineUnreadable):
        parse_coder_status("Here is my work.\nSTATUS: READY")


def test_later_quoted_status_is_ignored():
    assert parse_review_verdict("VERDICT: DO NOT SHIP\nThe format is VERDICT: SHIP") is ReviewVerdict.DO_NOT_SHIP


@pytest.mark.parametrize("text", ["**STATUS: READY**", "status: ready", "STATUS: READY.", "STATUS:READY"])
def test_bold_or_lowercase_is_unreadable(text):
    with pytest.raises(StatusLineUnreadable):
        parse_coder_status(text)


def test_needs_human_without_reason_is_unreadable():
    with pytest.raises(StatusLineUnreadable):
        parse_coder_status("STATUS: NEEDS_HUMAN ")


def test_empty_message_is_unreadable():
    with pytest.raises(StatusLineUnreadable):
        parse_qa_status("  \n\n")


def test_extract_decisions_stops_at_next_heading():
    text = "STATUS: READY\n## Decisions\n- Used SQLite for tests\n## Notes\nother"
    assert extract_decisions(text) == "- Used SQLite for tests"


def test_no_decisions_section_returns_none():
    assert extract_decisions("STATUS: READY\nnothing") is None


def test_empty_decisions_section_returns_none():
    assert extract_decisions("STATUS: READY\n## Decisions\n\n## Next\n") is None
