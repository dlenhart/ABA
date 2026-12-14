"""A real build: real Claude (your default model unless ANTHROPIC_MODEL is set) and real Docker.

Spends real usage. Run deliberately: ABA_RUN_END_TO_END=1 uv run pytest tests/test_end_to_end.py -v -s
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from aba.orchestrator import RunOutcome, run_plan
from aba.run_state import ItemStatus, RunState
from tests.helpers import approve_plan, run_git

pytestmark = pytest.mark.end_to_end

WORD_COUNT_PLAN = Path(__file__).parent / "fixtures" / "plans" / "word_count"


def test_word_count_app_is_built(tmp_path):
    repo = tmp_path / "wordcount"
    shutil.copytree(WORD_COUNT_PLAN, repo)
    run_git(repo, "init", "-q")
    approve_plan(repo)
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "approved plan")

    outcome = run_plan(repo)

    state = RunState.model_validate_json((repo / "aba" / "state.json").read_text())
    print("outcome:", outcome, "state:", state.items)
    assert outcome is RunOutcome.ALL_ITEMS_DONE
    assert state.items["I1"].status is ItemStatus.DONE
    assert state.items["final"].status is ItemStatus.DONE
    tests = " ".join(p.read_text() for p in (repo / "tests" / "acceptance" / "I1").rglob("*.py"))
    assert "S1" in tests and "S2" in tests
    report = (repo / "aba" / "REPORT.md").read_text()
    print(report)
    assert "| S1 |" in report and "| S2 |" in report
    assert not run_git(repo, "status", "--porcelain")
    for listing in (["ps", "-a", "--format", "{{.Names}}"], ["network", "ls", "--format", "{{.Name}}"]):
        names = subprocess.run(["docker", *listing], capture_output=True, text=True).stdout
        assert "aba-wordcount-" not in names
