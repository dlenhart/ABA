import os

import pytest

from aba.orchestrator.plan_loader import load_plan
from aba.orchestrator.run_state import (
    STATE_FILE,
    StepMarker,
    load_run_state,
    new_run_state,
    save_run_state,
)
from aba.policy_gate.roles import Role
from tests.plan_fixtures import copy_valid_plan_repo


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
