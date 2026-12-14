import os
import pytest
import subprocess
from pathlib import Path

from aba.plan import load_plan
from aba.policy_gate import Role
from aba.runtime import CommandResult
from aba.verify import (
    ABSENT,
    DENIAL_THRESHOLD,
    INTEGRITY_TARGETS,
    IntegrityGuard,
    IntegrityViolation,
    ReportUnreadable,
    UNIT_REPORT,
    changed_paths,
    check_denials,
    check_step_changes,
    find_dangerous_git_settings,
    parse_junit,
    run_acceptance_gate,
    run_unit_test_gate,
    take_snapshot,
)
from tests.fakes import FakeWorkbench, junit, passing
from tests.helpers import copy_valid_plan_repo, make_committed_repo, plant_filter, run_git


# --- gates ---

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
    assert workbench.events == ["clear", "execute", "quiesce"]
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


# --- git config audit ---

@pytest.fixture()
def repo(tmp_path):
    return make_committed_repo(tmp_path / "repo")


def test_clean_new_repo_has_no_findings(repo):
    assert find_dangerous_git_settings(repo) == []


@pytest.mark.parametrize("key, value", [
    ("filter.x.clean", "cat"),
    ("core.fsmonitor", "true"),
    ("diff.external", "x"),
    ("merge.x.driver", "x"),
    ("diff.x.textconv", "x"),
    ("include.path", "/tmp/other"),
    ("core.sshCommand", "x"),
    ("core.worktree", "/tmp/elsewhere"),
    ("core.excludesFile", "/tmp/x"),
    ("core.attributesFile", "/tmp/x"),
])
def test_flags_dangerous_setting(repo, key, value):
    run_git(repo, "config", key, value)
    assert f"git config {key.lower()} is not on ABA's allowlist" in find_dangerous_git_settings(repo)


def test_bare_true_is_flagged(repo):
    run_git(repo, "config", "core.bare", "true")
    assert "git config core.bare=true must be false" in find_dangerous_git_settings(repo)


def test_ordinary_settings_are_fine(repo):
    run_git(repo, "config", "user.name", "someone")
    run_git(repo, "remote", "add", "origin", "https://example.com/x.git")
    assert find_dangerous_git_settings(repo) == []


def test_gitdir_file_is_flagged(tmp_path):
    repo = tmp_path / "linked"
    repo.mkdir()
    (repo / ".git").write_text("gitdir: /tmp/elsewhere\n")
    assert find_dangerous_git_settings(repo)[0].startswith(".git is not a plain directory")


def test_flags_non_sample_hook(repo):
    (repo / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\n")
    assert "git hook pre-commit" in find_dangerous_git_settings(repo)


def test_audit_does_not_execute_filters(repo, tmp_path):
    marker = tmp_path / "filter-ran"
    plant_filter(repo, marker)
    assert "git config filter.evil.clean is not on ABA's allowlist" in find_dangerous_git_settings(repo)
    assert not marker.exists()


# --- integrity ---

@pytest.fixture()
def repo_integrity(tmp_path) -> Path:
    repo_integrity = tmp_path / "repo_integrity"
    repo_integrity.mkdir()
    subprocess.run(["git", "init", "-q", str(repo_integrity)], check=True)
    (repo_integrity / "aba").mkdir()
    (repo_integrity / "aba" / "plan.yaml").write_text("plan: original\n")
    (repo_integrity / "CLAUDE.md").write_text("# original\n")
    return repo_integrity


def test_unchanged_repo_has_no_changes(repo_integrity):
    assert changed_paths(take_snapshot(repo_integrity), take_snapshot(repo_integrity)) == []


def test_missing_targets_are_absent(repo_integrity):
    assert take_snapshot(repo_integrity)[".claude"] == ABSENT


@pytest.mark.parametrize(
    "mutate, expected",
    [
        (lambda r: (r / "aba" / "plan.yaml").write_text("plan: hacked\n"), ["aba"]),
        (lambda r: (r / "CLAUDE.md").unlink(), ["CLAUDE.md"]),
        (lambda r: (r / ".claude").mkdir(), [".claude"]),
        (lambda r: (r / ".git" / "config").write_text("[filter \"x\"]\n"), [".git/config"]),
        (lambda r: (r / ".git" / "hooks" / "pre-commit").write_text("touch ~/pwned"), [".git/hooks"]),
        (lambda r: (r / "aba" / "new.txt").write_text("x"), ["aba"]),
    ],
    ids=["content", "deleted", "created", "git-config", "git-hook", "new-file-in-dir"],
)
def test_detects_change(repo_integrity, mutate, expected):
    before = take_snapshot(repo_integrity)
    mutate(repo_integrity)
    assert changed_paths(before, take_snapshot(repo_integrity)) == expected


def test_detects_case_variant_write_on_case_insensitive_disk(repo_integrity):
    if not (repo_integrity / "claude.md").exists():
        pytest.skip("filesystem is case-sensitive")
    before = take_snapshot(repo_integrity)
    (repo_integrity / "claude.md").write_text("hacked\n")
    assert changed_paths(before, take_snapshot(repo_integrity)) == ["CLAUDE.md"]


def test_git_objects_changing_is_not_a_change(repo_integrity):
    before = take_snapshot(repo_integrity)
    (repo_integrity / ".git" / "objects" / "ab").mkdir(parents=True, exist_ok=True)
    (repo_integrity / ".git" / "objects" / "ab" / "cdef").write_text("blob")
    assert changed_paths(before, take_snapshot(repo_integrity)) == []


def test_symlinks_are_recorded_not_followed(repo_integrity, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("one")
    os.symlink(outside, repo_integrity / "aba" / "link")
    before = take_snapshot(repo_integrity)
    outside.write_text("two")
    assert changed_paths(before, take_snapshot(repo_integrity)) == []
    (repo_integrity / "aba" / "link").unlink()
    os.symlink(tmp_path, repo_integrity / "aba" / "link")
    assert changed_paths(before, take_snapshot(repo_integrity)) == ["aba"]


def test_symlinked_directory_is_not_walked(repo_integrity, tmp_path):
    big = tmp_path / "big"
    big.mkdir()
    os.symlink(big, repo_integrity / "aba" / "dirlink")
    before = take_snapshot(repo_integrity)
    (big / "file").write_text("x")
    assert changed_paths(before, take_snapshot(repo_integrity)) == []


def test_mismatched_snapshots_raise(repo_integrity):
    with pytest.raises(ValueError):
        changed_paths(take_snapshot(repo_integrity), take_snapshot(repo_integrity, targets=("aba",)))


def test_targets_cover_protected_paths():
    assert {".git/config", ".git/hooks", ".claude", "CLAUDE.md", "aba", "tests/acceptance"} <= set(INTEGRITY_TARGETS)


# --- integrity guard ---

def test_verify_passes_when_unchanged(repo):
    IntegrityGuard(repo).verify()


def test_verify_raises_on_git_config_change(repo):
    guard = IntegrityGuard(repo)
    with (repo / ".git" / "config").open("a") as config:
        config.write("[core]\n\tfsmonitor = touch x\n")
    with pytest.raises(IntegrityViolation) as raised:
        guard.verify()
    assert raised.value.changed == [".git/config"]


def test_allowed_change_passes(repo):
    guard = IntegrityGuard(repo)
    (repo / "tests" / "acceptance").mkdir(parents=True)
    guard.verify(allowed=frozenset({"tests/acceptance"}))


def test_accept_current_rebaselines(repo):
    guard = IntegrityGuard(repo)
    (repo / "aba" / "state.json").write_text("{}")
    guard.accept_current()
    guard.verify()


# --- junit reports ---

FIXTURES = Path(__file__).parent / "fixtures" / "junit"


def parse(name):
    return parse_junit((FIXTURES / name).read_text())


def test_pytest_report():
    report = parse("pytest.xml")
    assert (len(report.cases), report.ran, report.failed) == (3, 2, 1)


def test_vitest_report():
    report = parse("vitest.xml")
    assert (report.ran, report.failed) == (2, 0)
    assert "recipes > adds a recipe" in report.cases[0].name


def test_go_report():
    report = parse("go.xml")
    assert (report.ran, report.failed) == (2, 1)


def test_playwright_report_keeps_scenario_tags():
    report = parse("playwright.xml")
    assert (report.ran, report.failed) == (2, 0)
    assert any("[S1]" in case.name for case in report.cases)


def test_all_skipped_runs_nothing():
    assert parse("all_skipped.xml").ran == 0


def test_empty_suite_is_unreadable():
    with pytest.raises(ReportUnreadable):
        parse("empty.xml")


def test_malformed_is_unreadable():
    with pytest.raises(ReportUnreadable):
        parse("malformed.xml")


def test_doctype_is_rejected():
    with pytest.raises(ReportUnreadable):
        parse_junit('<!DOCTYPE x [<!ENTITY a "aaaa">]><testsuites><testcase name="&a;"/></testsuites>')


# --- step checks ---

def test_coder_changing_source_passes():
    check_step_changes(Role.CODER, "I1", [], ["src/app.py", "package.json"])


def test_coder_touching_acceptance_tests_raises():
    with pytest.raises(IntegrityViolation):
        check_step_changes(Role.CODER, "I1", ["tests/acceptance"], ["tests/acceptance/I1/x.spec.ts"])


def test_qa_writing_own_item_tests_passes():
    check_step_changes(Role.QA, "I1", ["tests/acceptance"], ["tests/acceptance/I1/add.spec.ts"])


def test_qa_writing_other_item_tests_raises():
    with pytest.raises(IntegrityViolation):
        check_step_changes(Role.QA, "I1", ["tests/acceptance"], ["tests/acceptance/I2/x.spec.ts"])


def test_qa_touching_source_raises():
    with pytest.raises(IntegrityViolation):
        check_step_changes(Role.QA, "I1", [], ["src/app.py"])


def test_qa_touching_other_protected_target_raises():
    with pytest.raises(IntegrityViolation):
        check_step_changes(Role.QA, "I1", ["tests/acceptance", "aba"], ["tests/acceptance/I1/x"])


def test_reviewer_with_any_change_raises():
    with pytest.raises(IntegrityViolation):
        check_step_changes(Role.REVIEWER, "I1", [], ["notes.md"])


def test_reviewer_with_no_change_passes():
    check_step_changes(Role.REVIEWER, "I1", [], [])


def test_pytest_dotted_classname_counts_as_location(plan):
    report = '<testsuites><testsuite><testcase classname="tests.acceptance.I1.test_add" name="test_[S1]_adds"/></testsuite></testsuites>'
    assert run_acceptance_gate(FakeWorkbench(scripted=[passing(report)]), plan, ("S1",)).passed


def test_gate_quiesces_after_running_tests(plan):
    workbench = FakeWorkbench(scripted=[passing(junit(("a", "passed")))])
    run_unit_test_gate(workbench, plan)
    assert workbench.events == ["clear", "execute", "quiesce"]


def test_playwright_version_mismatch_fails_before_running_tests(plan):
    workbench = FakeWorkbench(scripted=[], playwright_installed="1.67.0\n")
    result = run_acceptance_gate(workbench, plan, ("S1",))
    assert not result.passed
    assert "1.67.0" in result.summary and "1.66.0" in result.summary
    assert "execute" not in workbench.events


def test_matching_playwright_version_runs_tests(plan):
    workbench = FakeWorkbench(scripted=[passing(junit(("[S1] adds", "passed")))], playwright_installed="1.66.0\n")
    assert run_acceptance_gate(workbench, plan, ("S1",)).passed
