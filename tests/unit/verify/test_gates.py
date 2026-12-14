import pytest

from aba.orchestrator.plan_loader import load_plan
from aba.runtime.workbench import CommandResult
from aba.verify.gates import (
    DENIAL_THRESHOLD,
    UNIT_REPORT,
    check_denials,
    run_acceptance_gate,
    run_unit_test_gate,
)
from tests.fakes.fake_workbench import FakeWorkbench, junit, passing
from tests.plan_fixtures import copy_valid_plan_repo


@pytest.fixture()
def plan(tmp_path):
    return load_plan(copy_valid_plan_repo(tmp_path / "repo", with_git=False))


def test_unit_gate_passes(plan):
    workbench = FakeWorkbench(scripted=[passing(junit(("a", "passed"), ("b", "passed")))])
    result = run_unit_test_gate(workbench, plan)
    assert result.passed
    assert result.summary == "unit tests: 2 ran, 0 failed"
    assert workbench.commands == [plan.run.unit_tests]


def test_gate_passes_report_path_variable(plan):
    workbench = FakeWorkbench(scripted=[passing(junit(("a", "passed")))])
    run_unit_test_gate(workbench, plan)
    assert workbench.environments == [{"ABA_REPORT_PATH": f"/aba-reports/{UNIT_REPORT}"}]


def test_gate_clears_stale_report_first(plan):
    workbench = FakeWorkbench(scripted=[(CommandResult(0, "", False), None)])
    workbench.reports[UNIT_REPORT] = junit(("stale", "passed"))
    result = run_unit_test_gate(workbench, plan)
    assert workbench.events == ["clear", "execute"]
    assert not result.passed
    assert "no report" in result.summary


def test_unit_gate_fails_on_failed_test(plan):
    result = run_unit_test_gate(FakeWorkbench(scripted=[passing(junit(("a", "passed"), ("b", "failed")))]), plan)
    assert not result.passed
    assert "failed: suite b" in result.details


def test_unit_gate_fails_on_nonzero_exit(plan):
    result = run_unit_test_gate(FakeWorkbench(scripted=[(CommandResult(1, "boom", False), junit(("a", "passed")))]), plan)
    assert not result.passed
    assert result.details == "boom"


def test_unit_gate_fails_when_no_tests_ran(plan):
    result = run_unit_test_gate(FakeWorkbench(scripted=[passing(junit(("a", "skipped")))]), plan)
    assert not result.passed
    assert "no tests ran" in result.details


def test_unit_gate_fails_on_unreadable_report(plan):
    result = run_unit_test_gate(FakeWorkbench(scripted=[passing("<not xml")]), plan)
    assert not result.passed
    assert "unreadable" in result.summary


def test_unit_gate_fails_on_timeout(plan):
    result = run_unit_test_gate(FakeWorkbench(scripted=[(CommandResult(124, "", True), None)]), plan)
    assert not result.passed
    assert "timed out" in result.summary


def test_acceptance_gate_passes_with_every_scenario(plan):
    report = junit(("[S1] adds", "passed"), ("[S2] persists", "passed"))
    assert run_acceptance_gate(FakeWorkbench(scripted=[passing(report)]), plan, ("S1", "S2")).passed


def test_acceptance_gate_requires_every_scenario(plan):
    result = run_acceptance_gate(FakeWorkbench(scripted=[passing(junit(("[S1] adds", "passed")))]), plan, ("S1", "S2"))
    assert not result.passed
    assert "no test for scenario S2" in result.details


def test_acceptance_gate_fails_on_skipped_scenario(plan):
    report = junit(("[S1] adds", "passed"), ("[S2] persists", "skipped"))
    result = run_acceptance_gate(FakeWorkbench(scripted=[passing(report)]), plan, ("S1", "S2"))
    assert not result.passed
    assert "skipped test for scenario S2" in result.details


def test_scenario_tag_needs_brackets(plan):
    report = junit(("S1 adds", "passed"))
    assert not run_acceptance_gate(FakeWorkbench(scripted=[passing(report)]), plan, ("S1",)).passed


def test_denials_below_threshold_pass():
    assert check_denials(["Bash"] * (DENIAL_THRESHOLD - 1)).passed


def test_denials_at_threshold_fail():
    result = check_denials(["Bash", "Write", "Bash"])
    assert not result.passed
    assert "Bash, Write, Bash" in result.details


def test_acceptance_test_outside_owner_folder_does_not_count(plan):
    report = junit(("[S1] adds", "passed", "src/fake.spec.ts"))
    result = run_acceptance_gate(FakeWorkbench(scripted=[passing(report)]), plan, ("S1",))
    assert not result.passed
    assert "no test for scenario S1" in result.details


def test_acceptance_test_in_other_items_folder_does_not_count(plan):
    report = junit(("[S1] adds", "passed", "tests/acceptance/I2/x.spec.ts"))
    assert not run_acceptance_gate(FakeWorkbench(scripted=[passing(report)]), plan, ("S1",)).passed


def test_acceptance_location_with_full_path_counts(plan):
    report = junit(("[S1] adds", "passed", "tests/acceptance/I1/add.spec.ts"))
    assert run_acceptance_gate(FakeWorkbench(scripted=[passing(report)]), plan, ("S1",)).passed
