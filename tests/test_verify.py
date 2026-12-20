import os
import pytest
import shutil
import subprocess
from pathlib import Path

from aba.plan import load_plan
from aba.policy_gate import Role
from aba.runtime import CommandResult
from aba.verify import (
    ABSENT,
    DENIAL_THRESHOLD,
    SCENARIO_TAG_HINT,
    INTEGRITY_TARGETS,
    IntegrityGuard,
    IntegrityViolation,
    ReportUnreadable,
    UNIT_REPORT,
    changed_paths,
    check_denials,
    check_plan_files,
    check_step_changes,
    describe_approval,
    find_dangerous_git_settings,
    parse_junit,
    run_acceptance_gate,
    run_unit_test_gate,
    take_snapshot,
)
from tests.fakes import FakeWorkbench, junit, passing
from tests.helpers import (
    approve_plan, copy_valid_plan_repo, edit_plan, make_checkable_repo, make_committed_repo, plant_filter, run_git,
)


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


def test_missing_scenario_feedback_says_how_to_tag_a_test(plan):
    untagged = junit(("[S1] adds", "passed"), ("test_persists", "passed"))
    result = run_acceptance_gate(FakeWorkbench(scripted=[passing(untagged)]), plan, ("S1", "S2"))
    assert result.details.splitlines() == ["no test for scenario S2", SCENARIO_TAG_HINT]
    assert '@pytest.mark.parametrize("scenario", ["S1"])' in SCENARIO_TAG_HINT


def test_passing_gate_has_no_tag_hint(plan):
    report = junit(("[S1] adds", "passed"), ("[S2] persists", "passed"))
    assert SCENARIO_TAG_HINT not in run_acceptance_gate(FakeWorkbench(scripted=[passing(report)]), plan, ("S1", "S2")).details


def test_acceptance_gate_fails_on_skipped_scenario(plan):
    report = junit(("[S1] adds", "passed"), ("[S2] persists", "skipped"))
    result = run_acceptance_gate(FakeWorkbench(scripted=[passing(report)]), plan, ("S1", "S2"))
    assert not result.passed
    assert "skipped test for scenario S2" in result.details


FAILED_REPORT = ('<testsuites><testsuite><testcase name="[S1] adds"><failure message="short">'
                 'Error: page.goto: net::ERR_SSL_PROTOCOL_ERROR</failure></testcase>'
                 '<testcase name="[S2] persists"/></testsuite></testsuites>')


def test_failed_command_names_the_failed_tests_before_its_output(plan):
    failed = (CommandResult(1, "a long database log", False), FAILED_REPORT)
    details = run_acceptance_gate(FakeWorkbench(scripted=[failed]), plan, ("S1", "S2")).details
    assert details.startswith("failed: [S1] adds\n") and "ERR_SSL_PROTOCOL_ERROR" in details
    assert "[S2]" not in details and details.endswith("a long database log")


def test_failed_command_without_a_report_shows_its_output(plan):
    failed = (CommandResult(1, "npm ERR!", False), None)
    assert run_acceptance_gate(FakeWorkbench(scripted=[failed]), plan, ("S1",)).details == "npm ERR!"


def test_failure_text_has_the_error_first_and_is_cut_at_whole_words():
    source = "def test_a(): pass " * 500
    case = parse_junit('<testsuite><testcase name="a"><failure message="AssertionError: assert 1 == 2">'
                       f'{source}secret-{"x" * 100} test_a.py:9: AssertionError</failure></testcase></testsuite>').cases[0]
    assert case.failure.startswith("AssertionError: assert 1 == 2") and case.failure.endswith("test_a.py:9: AssertionError")
    assert len(case.failure) <= 810
    cut = parse_junit(f'<testsuite><testcase name="a"><failure>{"word " * 79}{"p" * 900}</failure></testcase></testsuite>')
    assert "p" not in cut.cases[0].failure


def test_many_failures_are_named_then_counted(plan):
    cases = "".join(f'<testcase name="t{index}"><failure>why{index}</failure></testcase>' for index in range(70))
    failed = (CommandResult(1, "", False), f"<testsuite>{cases}</testsuite>")
    details = run_acceptance_gate(FakeWorkbench(scripted=[failed]), plan, ("S1",)).details
    assert "why9" in details and "why10" not in details
    assert "failed: t49" in details and "failed: t50" not in details and "and 20 more failed tests" in details


def test_longer_scenario_id_is_not_a_tag_for_a_shorter_one():
    from aba.verify import _tags_in

    ids = ("S1", "S1-empty", "S2")
    assert _tags_in("test_x[S1-empty]", ids) == {"S1-empty"}
    assert _tags_in("test_x[abc-S1-empty-S2]", ids) == {"S1-empty", "S2"}
    assert _tags_in("test_x[S1-S1-empty]", ids) == {"S1", "S1-empty"}
    assert _tags_in("[S2] handles a-S1-b [x]", ids) == {"S2"}


@pytest.mark.parametrize("name, counts", [
    ("test_rejects[--percent-abc-allowed0-S1]", True),
    ("test_rejects[S1-abc]", True),
    ("test_rejects[a-S1-b]", True),
    ("test_rejects[abc-S10]", False),
    ("test_rejects[abc-XS1]", False),
    ("test_S1_rejects[abc]", False),
])
def test_scenario_tag_among_several_pytest_parameters(plan, name, counts):
    report = junit((name, "passed"))
    assert run_acceptance_gate(FakeWorkbench(scripted=[passing(report)]), plan, ("S1",)).passed is counts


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
        (lambda r: ((r / ".claude").mkdir(), (r / ".claude" / "settings.json").write_text("{}")), [".claude"]),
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


def test_discarded_step_is_compared_with_the_baseline_before_it(repo):
    guard = IntegrityGuard(repo)
    planted = repo / "aba" / "planted.md"
    planted.write_text("x")
    guard.accept_step_changes()
    guard.verify()
    guard.return_to_step_start()
    with pytest.raises(IntegrityViolation):
        guard.verify()
    planted.unlink()
    guard.verify()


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


def test_qa_may_update_finished_items_tests_but_not_the_runner():
    check_step_changes(Role.QA, "I3", ["tests/acceptance"], ["tests/acceptance/I1/x.spec.ts"], ("I1",))
    for path in ("tests/acceptance/I2/x.spec.ts", "tests/acceptance/playwright.config.ts"):
        with pytest.raises(IntegrityViolation):
            check_step_changes(Role.QA, "I3", ["tests/acceptance"], [path], ("I1",))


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


def test_empty_directory_counts_as_absent(tmp_path):
    from aba.verify import ABSENT, take_snapshot

    (tmp_path / ".claude").mkdir()
    assert take_snapshot(tmp_path, (".claude",)) == {".claude": ABSENT}
    (tmp_path / ".claude" / "settings.json").write_text("{}")
    assert take_snapshot(tmp_path, (".claude",)) != {".claude": ABSENT}


# --- compose validation (Plan 4) ---

import copy as _copy
import json as _json

COMPOSE_FIXTURE = Path(__file__).parent / "fixtures" / "compose" / "web_resolved.json"


@pytest.fixture()
def compose_repo(tmp_path):
    repo = (tmp_path / "app").resolve()
    repo.mkdir()
    resolved = _json.loads(COMPOSE_FIXTURE.read_text().replace("{repo}", str(repo)))
    return repo, resolved


def test_typical_web_compose_accepted(compose_repo):
    from aba.verify import check_compose_config

    repo, resolved = compose_repo
    assert check_compose_config(resolved, repo) == []


def _web(resolved):
    return resolved["services"]["web"]


def _escape_link(repo, resolved):
    (repo / "escape").symlink_to(repo.parent)
    _web(resolved)["volumes"] = [{"type": "bind", "source": str(repo / "escape"), "target": "/x"}]


REFUSALS = {
    "privileged": lambda repo, r: _web(r).update(privileged=True),
    "cap_add": lambda repo, r: _web(r).update(cap_add=["SYS_ADMIN"]),
    "network_mode_host": lambda repo, r: _web(r).update(network_mode="host"),
    "pid_host": lambda repo, r: _web(r).update(pid="host"),
    "ipc_host": lambda repo, r: _web(r).update(ipc="host"),
    "docker_socket": lambda repo, r: _web(r).update(volumes=[{"type": "bind", "source": "/var/run/docker.sock", "target": "/var/run/docker.sock"}]),
    "bind_outside": lambda repo, r: _web(r).update(volumes=[{"type": "bind", "source": "/Users", "target": "/host"}]),
    "bind_symlink_escape": _escape_link,
    "context_outside": lambda repo, r: _web(r)["build"].update(context=str(repo.parent)),
    "context_url": lambda repo, r: _web(r)["build"].update(context="https://github.com/x/y.git"),
    "build_ssh": lambda repo, r: _web(r)["build"].update(ssh=["default"]),
    "build_secrets": lambda repo, r: _web(r)["build"].update(secrets=["token"]),
    "build_network_host": lambda repo, r: _web(r)["build"].update(network="host"),
    "env_file_outside": lambda repo, r: _web(r).update(env_file=[{"path": str(Path.home() / ".aws" / "credentials")}]),
    "volume_driver_opts": lambda repo, r: (r.update(volumes={"data": {"name": "d", "driver_opts": {"type": "none", "o": "bind", "device": "/"}}}),
                                           _web(r).update(volumes=[{"type": "volume", "source": "data", "target": "/d"}])),
    "external_network": lambda repo, r: r["networks"].update(outside={"name": "bridge", "external": True}),
    "top_level_secrets": lambda repo, r: r.update(secrets={"s": {"file": "/etc/passwd"}}),
    "container_name": lambda repo, r: _web(r).update(container_name="aba-x-workbench"),
    "security_opt": lambda repo, r: _web(r).update(security_opt=["seccomp:unconfined"]),
    "devices": lambda repo, r: _web(r).update(devices=["/dev/sda"]),
    "writable_repo_bind": lambda repo, r: _web(r).update(volumes=[{"type": "bind", "source": str(repo), "target": "/app"}]),
    "writable_git_bind": lambda repo, r: _web(r).update(volumes=[{"type": "bind", "source": str(repo / ".git"), "target": "/x", "read_only": False}]),
    "foreign_volume_name": lambda repo, r: (r.update(volumes={"data": {"name": "aba-other-postgres-data"}}),
                                            _web(r).update(volumes=[{"type": "volume", "source": "data", "target": "/d"}])),
    "foreign_network_name": lambda repo, r: r["networks"]["default"].update(name="aba-other-net"),
}


@pytest.mark.parametrize("mutate", REFUSALS.values(), ids=REFUSALS.keys())
def test_compose_refusals(compose_repo, mutate):
    from aba.verify import check_compose_config

    repo, resolved = compose_repo
    mutate(repo, resolved)
    assert check_compose_config(resolved, repo) != []


def test_unknown_key_refused(compose_repo):
    from aba.verify import check_compose_config

    repo, resolved = compose_repo
    _web(resolved)["brand_new_option"] = True
    assert check_compose_config(resolved, repo) == ["services.web.brand_new_option is not allowed"]


def test_bind_and_env_file_inside_repo_accepted(compose_repo):
    from aba.verify import check_compose_config

    repo, resolved = compose_repo
    resolved["volumes"] = {"cache": {"name": "hello_web_cache"}}
    _web(resolved)["volumes"] = [
        {"type": "bind", "source": str(repo / "config"), "target": "/config", "read_only": True, "bind": {}},
        {"type": "volume", "source": "cache", "target": "/cache", "volume": {}},
    ]
    _web(resolved)["env_file"] = [{"path": str(repo / "app.env"), "required": True}]
    assert check_compose_config(resolved, repo) == []


def test_compose_rules_name_the_package():
    from aba.plan import load_plan
    from aba.verify import describe_compose_rules
    from tests.helpers import VALID_PLAN_FIXTURE

    rules = describe_compose_rules(load_plan(VALID_PLAN_FIXTURE))
    assert "`web` service" in rules and "IP address>:3000" in rules and "http://web" not in rules


# --- output scan (Plan 4) ---

from aba.runtime import CommandResult as _CommandResult  # noqa: E402

GITLEAKS_WITH_SECRET = _json.dumps([{
    "RuleID": "aws-access-token", "Description": "AWS key", "StartLine": 3, "File": "/tmp/aba-scan/src/config.py",
    "Secret": "hunter2-xyz", "Match": "key = hunter2-xyz",
}])
SEMGREP_MIXED = _json.dumps({"results": [
    {"check_id": "opt.semgrep.rules.python.shell-true", "path": "/tmp/aba-scan/src/tool.py", "start": {"line": 9},
     "extra": {"severity": "ERROR", "message": "shell=True"}},
    {"check_id": "opt.semgrep.rules.python.md5", "path": "/tmp/aba-scan/src/hash.py", "start": {"line": 2},
     "extra": {"severity": "WARNING", "message": "weak hash"}},
], "errors": []})


def scan_workbench(gitleaks="[]", semgrep='{"results": []}', allow_output=""):
    from tests.fakes import FakeWorkbench

    ok = _CommandResult(0, "", False)
    return FakeWorkbench(scripted=[(ok, None), (ok, gitleaks), (ok, semgrep), (_CommandResult(0, allow_output, False), None)])


def test_gitleaks_findings_never_include_secret():
    from aba.verify import parse_gitleaks_report

    findings = parse_gitleaks_report(GITLEAKS_WITH_SECRET)
    assert findings == ["src/config.py:3 aws-access-token: AWS key"]
    assert "hunter2" not in "".join(findings)


def test_semgrep_error_fails_warning_is_note():
    from aba.verify import run_output_scan

    result = run_output_scan(scan_workbench(semgrep=SEMGREP_MIXED))
    assert not result.gate.passed
    assert result.gate.details == "src/tool.py:9 python.shell-true: shell=True"
    assert result.notes == ("src/hash.py:2 python.md5: weak hash",)


def test_clean_scan_passes():
    from aba.verify import run_output_scan

    result = run_output_scan(scan_workbench())
    assert result.gate.passed and result.notes == ()


def test_scan_commands_ignore_suppressions():
    from aba.verify import run_output_scan

    workbench = scan_workbench()
    run_output_scan(workbench)
    copy, gitleaks, semgrep, _ = workbench.commands
    assert "clone" in copy and "rm -rf .git" in copy
    for name in (".semgrepignore", ".gitleaksignore", ".gitleaks.toml", ".gitignore"):
        assert f"-name {name}" in copy  # deleted at any depth
    assert copy.endswith(": > .semgrepignore")  # turns off Semgrep's default ignore list
    assert "--redact" in gitleaks and "/tmp/aba-scan" in gitleaks
    assert "--disable-nosem" in semgrep and "--metrics off" in semgrep
    assert workbench.events[-1] == "quiesce"


def test_gitleaks_allow_comment_is_a_finding():
    from aba.verify import run_output_scan

    result = run_output_scan(scan_workbench(allow_output="/tmp/aba-scan/src/keys.py\n"))
    assert "src/keys.py: a `gitleaks:allow` comment" in result.gate.details


def test_missing_report_raises_final_check_error():
    from aba.verify import FinalCheckError, run_output_scan

    with pytest.raises(FinalCheckError, match="semgrep.json"):
        run_output_scan(scan_workbench(semgrep=None))


# --- final check (Plan 4) ---

from aba.runtime import DockerResult as _DockerResult  # noqa: E402
from tests.fakes import FakeDocker, FakeWorkbench, junit, passing  # noqa: E402

_OK = _CommandResult(0, "ok", False)
_UNIT = passing(junit(("unit", "passed")))
_BOTH = passing(junit(("[S1] adds", "passed"), ("[S2] persists", "passed")))


def final_script(checkout=_OK, unit=_UNIT, acceptance=_BOTH, smoke=(_OK,), packaged=((_OK, None), _BOTH), semgrep='{"results": []}'):
    return [(_OK, None), (checkout, None), unit, acceptance, *[(result, None) for result in smoke],
            *packaged, (_OK, None), (_OK, "[]"), (_OK, semgrep), (_OK, None)]


def final_harness(tmp_path, script, app_kind="web", resolved_change=None, compose_file=True):
    from aba.plan import load_plan
    from aba.runtime import ComposeStack
    from tests.helpers import copy_valid_plan_repo, edit_plan

    repo = copy_valid_plan_repo(tmp_path / "repo").resolve()
    if app_kind == "cli":
        edit_plan(repo, lambda d: (d.pop("package"), d.update(app_kind="cli")))
    if compose_file:
        (repo / "docker-compose.yml").write_text("services: {}\n")
    resolved = _json.loads(COMPOSE_FIXTURE.read_text().replace("{repo}", str(repo)))
    resolved["services"]["web"]["ports"][0].update(target=3000, published="8080")
    if resolved_change:
        resolved_change(resolved)
    compose = f"compose -f {repo / 'docker-compose.yml'}"
    docker = FakeDocker(responses={
        "compose version": [_DockerResult(0, "5.1.1\n", "", False)],
        f"{compose} -p aba-final config": [_DockerResult(0, _json.dumps(resolved), "", False)],
        "inspect -f {{json .NetworkSettings.Networks}}": [_DockerResult(0, '{"aba-final_default": {"IPAddress": "172.20.0.3"}}', "", False)],
    })
    original_run = docker.run

    def run(arguments, timeout_seconds, stdin=None):
        if arguments[-3:-1] == ["ps", "-q"]:
            docker.calls.append(list(arguments))
            return _DockerResult(0, "container1\n", "", False)
        return original_run(arguments, timeout_seconds, stdin)

    docker.run = run
    stack = ComposeStack(docker, repo, "aba-final", tmp_path / "control" / "override.yml")
    workbench = FakeWorkbench(scripted=list(script))
    return workbench, docker, load_plan(repo), stack


def verbs(docker):
    return [" ".join(call[call.index("-p") + 2:] if "-p" in call else call[:2]) for call in docker.calls]


def test_sections_run_in_order_in_fresh_checkout(tmp_path):
    from aba.verify import run_final_check

    workbench, docker, plan, stack = final_harness(tmp_path, final_script())
    result = run_final_check(workbench, plan, stack)
    assert result.passed, result.sections
    assert [name for name, _ in result.sections] == [
        "fresh checkout", "unit tests", "acceptance tests", "smoke test", "packaged run", "output scan"]
    assert "clone -q --no-hardlinks /workspace /tmp/aba-final" in workbench.commands[0]
    assert all(command.startswith("cd /tmp/aba-final") for command in workbench.commands[1:4])
    assert result.workbench_scenarios == {"S1": "passed", "S2": "passed"}
    assert result.packaged_scenarios == {"S1": "passed", "S2": "passed"}


def test_install_failure_stops_early(tmp_path):
    from aba.verify import run_final_check

    workbench, docker, plan, stack = final_harness(tmp_path, [(_OK, None), (_CommandResult(1, "npm ERR!", False), None)])
    result = run_final_check(workbench, plan, stack)
    assert not result.passed
    assert [name for name, _ in result.sections] == ["fresh checkout"]
    assert "npm ERR!" in result.sections[0][1].details
    assert docker.calls == []


def test_failures_from_all_sections_reported_together(tmp_path):
    from aba.verify import run_final_check

    script = final_script(unit=passing(junit(("unit", "failed"))), smoke=(_CommandResult(1, "start exited within 15s", False),),
                          semgrep=SEMGREP_MIXED)
    workbench, docker, plan, stack = final_harness(tmp_path, script)
    result = run_final_check(workbench, plan, stack)
    failed = [name for name, gate in result.sections if not gate.passed]
    assert failed == ["unit tests", "smoke test", "output scan"]
    assert result.notes == ("src/hash.py:2 python.md5: weak hash",)


def test_acceptance_covers_every_scenario(tmp_path):
    from aba.verify import run_final_check

    only_s1 = passing(junit(("[S1] adds", "passed")))
    workbench, docker, plan, stack = final_harness(tmp_path, final_script(acceptance=only_s1))
    result = run_final_check(workbench, plan, stack)
    acceptance = dict(result.sections)["acceptance tests"]
    assert not acceptance.passed and "no test for scenario S2" in acceptance.details
    assert result.workbench_scenarios == {"S1": "passed", "S2": "missing"}


def test_smoke_script_uses_the_plans_commands_verbatim(tmp_path):
    from aba.verify import run_final_check

    workbench, docker, plan, stack = final_harness(tmp_path, final_script())
    run_final_check(workbench, plan, stack)
    smoke = workbench.commands[4]
    assert f"( {plan.run.start} ) > /tmp/aba-smoke.log" in smoke and f"( {plan.run.stop} ) ||" in smoke
    assert "sleep 15" in smoke and "{" + "start}" not in smoke


def test_cli_smoke_requires_exit_zero(tmp_path):
    from aba.verify import run_final_check

    script = final_script(smoke=(_CommandResult(2, "usage: app", False),), packaged=())
    # The failed start ends the CLI smoke test, so no stop command runs.
    workbench, docker, plan, stack = final_harness(tmp_path, script, app_kind="cli")
    result = run_final_check(workbench, plan, stack)
    smoke = dict(result.sections)["smoke test"]
    assert not smoke.passed and "`start` did not exit 0" in smoke.summary


def test_packaged_run_sets_app_url(tmp_path):
    from aba.verify import run_final_check

    workbench, docker, plan, stack = final_harness(tmp_path, final_script())
    result = run_final_check(workbench, plan, stack)
    packaged_environment = workbench.environments[6]
    assert packaged_environment["ABA_APP_URL"] == "http://172.20.0.3:3000"
    assert result.app_url == "http://localhost:8080"
    assert ["network", "connect", "aba-final_default", workbench.name] in docker.calls


def test_packaged_run_always_tears_down(tmp_path):
    from aba.verify import run_final_check

    workbench, docker, plan, stack = final_harness(tmp_path, final_script(packaged=()))
    docker.responses[f"compose -f {plan and stack.compose_file} -f"] = [_DockerResult(1, "", "port is already allocated", False)]
    result = run_final_check(workbench, plan, stack)
    packaged = dict(result.sections)["packaged run"]
    assert not packaged.passed and "port is already allocated" in packaged.details
    up_index = next(i for i, call in enumerate(docker.calls) if "up" in call)
    assert any("down" in call for call in docker.calls[up_index:])


def test_packaged_run_tears_down_when_a_step_raises(tmp_path):
    from aba.runtime import DockerUnavailable
    from aba.verify import run_packaged_check

    workbench, docker, plan, stack = final_harness(tmp_path, [])
    original = docker.run

    def failing_connect(arguments, timeout_seconds, stdin=None):
        if arguments[:2] == ["network", "connect"]:
            raise DockerUnavailable("Cannot connect to the Docker daemon")
        return original(arguments, timeout_seconds, stdin)

    docker.run = failing_connect
    with pytest.raises(DockerUnavailable):
        run_packaged_check(workbench, plan, stack)
    assert any(call[-3:] == ["down", "-v", "--remove-orphans"] for call in docker.calls[-6:])


def test_leftover_final_stack_removed_first(tmp_path):
    from aba.verify import run_packaged_check

    workbench, docker, plan, stack = final_harness(tmp_path, [(_OK, None), _BOTH])
    run_packaged_check(workbench, plan, stack)
    compose_calls = [call for call in docker.calls if call[0] == "compose" and call[1] != "version"]
    assert compose_calls[0][-3:] == ["down", "-v", "--remove-orphans"]


def test_compose_findings_skip_up(tmp_path):
    from aba.verify import run_packaged_check

    workbench, docker, plan, stack = final_harness(
        tmp_path, [], resolved_change=lambda r: r["services"]["web"].update(privileged=True))
    gate, _ = run_packaged_check(workbench, plan, stack)
    assert not gate.passed and "services.web.privileged is not allowed" in gate.details
    assert not any("up" in call for call in docker.calls)


def test_missing_compose_file_is_a_finding(tmp_path):
    from aba.verify import run_packaged_check

    workbench, docker, plan, stack = final_harness(tmp_path, [], compose_file=False)
    gate, _ = run_packaged_check(workbench, plan, stack)
    assert "there is no docker-compose.yml" in gate.details


def test_packaged_app_that_never_listens_is_a_finding(tmp_path):
    from aba.verify import run_packaged_check

    workbench, docker, plan, stack = final_harness(tmp_path, [(_CommandResult(1, "", False), None)])
    gate, _ = run_packaged_check(workbench, plan, stack)
    assert not gate.passed and "port 3000" in gate.details and "0.0.0.0" in gate.details
    assert "/dev/tcp/172.20.0.3/3000" in workbench.commands[0]


def test_cli_service_is_named_only_when_there_is_one(tmp_path):
    from aba.verify import GateResult, _cli_service

    passed = GateResult(True, "", "")
    _, _, plan, stack = final_harness(tmp_path, [], app_kind="cli",
                                      resolved_change=lambda r: r.update(services={"tip": {}}))
    assert _cli_service(plan, stack, passed) == "tip"
    _, _, plan, stack = final_harness(tmp_path / "two", [], app_kind="cli",
                                      resolved_change=lambda r: r.update(services={"tip": {}, "db": {}}))
    assert _cli_service(plan, stack, passed) is None


def test_cli_packaged_run_builds_only(tmp_path):
    from aba.verify import run_packaged_check

    workbench, docker, plan, stack = final_harness(tmp_path, [], app_kind="cli")
    gate, app_url = run_packaged_check(workbench, plan, stack)
    assert gate.passed and app_url is None
    assert any(call[-1] == "build" for call in docker.calls)
    assert not any("up" in call for call in docker.calls)


def test_unknown_package_service_is_a_finding(tmp_path):
    from aba.verify import run_packaged_check

    def rename(resolved):
        resolved["services"]["app"] = resolved["services"].pop("web")

    workbench, docker, plan, stack = final_harness(tmp_path, [], resolved_change=rename)
    gate, _ = run_packaged_check(workbench, plan, stack)
    assert "package service `web` is not in docker-compose.yml" in gate.details


def test_compose_unavailable_is_final_check_error(tmp_path):
    from aba.verify import FinalCheckError, run_packaged_check

    workbench, docker, plan, stack = final_harness(tmp_path, [])
    docker.responses["compose version"] = [_DockerResult(1, "", "docker: 'compose' is not a docker command", False)]
    with pytest.raises(FinalCheckError):
        run_packaged_check(workbench, plan, stack)


# --- plan check ---

def _findings(repo: Path) -> str:
    return "\n".join(check_plan_files(repo))


def test_check_passes_a_complete_plan(tmp_path):
    assert check_plan_files(make_checkable_repo(tmp_path / "repo")) == []


def test_check_reports_every_problem_at_once(tmp_path):
    repo = make_checkable_repo(tmp_path / "repo")
    (repo / "docs/product/spec.md").unlink()
    (repo / "tests/acceptance/playwright.config.ts").unlink()
    edit_plan(repo, lambda d: d["run"].update(unit_tests="npx vitest run"))
    findings = _findings(repo)
    assert "docs/product/spec.md is missing or empty" in findings
    assert "tests/acceptance/ has no runner configuration" in findings
    assert "run.unit_tests must write JUnit XML to $ABA_REPORT_PATH" in findings


def test_check_reports_an_invalid_plan_and_still_checks_files(tmp_path):
    repo = make_checkable_repo(tmp_path / "repo")
    edit_plan(repo, lambda d: d["items"][0].update(acceptance=["S9"]))
    (repo / "docs/architecture/overview.md").write_text("  \n")
    findings = _findings(repo)
    assert "aba/plan.yaml:" in findings and "unknown scenario 'S9'" in findings
    assert "docs/architecture/overview.md is missing or empty" in findings


def test_check_requires_a_git_repository(tmp_path):
    repo = make_checkable_repo(tmp_path / "repo")
    shutil.rmtree(repo / ".git")
    assert "is not a git repository: run git init" in _findings(repo)


def test_check_refuses_a_workbench_dockerfile_with_from(tmp_path):
    repo = make_checkable_repo(tmp_path / "repo")
    (repo / "aba/workbench.Dockerfile").write_text("FROM alpine\n")
    assert "found FROM" in _findings(repo)


def test_check_flags_unfilled_placeholders(tmp_path):
    repo = make_checkable_repo(tmp_path / "repo")
    config = repo / "tests/acceptance/playwright.config.ts"
    config.write_text(config.read_text() + "// command: '{{START_COMMAND}}'\n")
    assert "tests/acceptance/playwright.config.ts still has an unfilled {{placeholder}}" in _findings(repo)


def test_check_ignores_files_in_item_folders(tmp_path):
    repo = make_checkable_repo(tmp_path / "repo")
    (repo / "tests/acceptance/I1").mkdir()
    (repo / "tests/acceptance/I1/notes.md").write_text("{{not a template}}")
    assert check_plan_files(repo) == []


def test_check_requires_app_url_for_web_but_not_cli(tmp_path):
    repo = make_checkable_repo(tmp_path / "repo")
    (repo / "tests/acceptance/playwright.config.ts").write_text("const report = process.env.ABA_REPORT_PATH;\n")
    assert "must test ABA_APP_URL when it is set" in _findings(repo)

    def make_cli(document):
        document.update(app_kind="cli")
        document.pop("package")
    edit_plan(repo, make_cli)
    assert check_plan_files(repo) == []


def test_check_accepts_report_path_in_the_runner_config(tmp_path):
    repo = make_checkable_repo(tmp_path / "repo")
    assert "ABA_REPORT_PATH" not in load_plan(repo).run.acceptance_tests
    assert check_plan_files(repo) == []
    (repo / "tests/acceptance/playwright.config.ts").write_text("const appUrl = process.env.ABA_APP_URL;\n")
    assert "run.acceptance_tests must write JUnit XML to $ABA_REPORT_PATH" in _findings(repo)


def test_check_requires_the_acceptance_command_to_use_the_acceptance_folder(tmp_path):
    repo = make_checkable_repo(tmp_path / "repo")
    edit_plan(repo, lambda d: d["run"].update(acceptance_tests="npx playwright test"))
    assert "run.acceptance_tests must run the tests under tests/acceptance/" in _findings(repo)


def test_describe_approval_states(tmp_path):
    repo = make_checkable_repo(tmp_path / "repo")
    assert describe_approval(repo) == "Not approved yet."
    approve_plan(repo)
    assert describe_approval(repo).startswith("Approved by tester at ")
    (repo / "docs/product/spec.md").write_text("# Changed\n")
    assert describe_approval(repo).startswith("Changed since tester approved it at ")


def test_check_ignores_variables_named_only_in_comments(tmp_path):
    repo = make_checkable_repo(tmp_path / "repo")
    (repo / "tests/acceptance/playwright.config.ts").write_text(
        "// uses ABA_APP_URL and writes ABA_REPORT_PATH\nexport default {};\n"
    )
    findings = _findings(repo)
    assert "must test ABA_APP_URL" in findings
    assert "run.acceptance_tests must write JUnit XML to $ABA_REPORT_PATH" in findings


def test_check_requires_junitxml_in_a_pytest_acceptance_command(tmp_path):
    repo = make_checkable_repo(tmp_path / "repo")
    (repo / "tests/acceptance/playwright.config.ts").unlink()
    (repo / "tests/acceptance/conftest.py").write_text('"""Run with --junitxml=$ABA_REPORT_PATH"""\nREPORT = "ABA_REPORT_PATH"\n')

    def make_cli(document):
        document.update(app_kind="cli")
        document.pop("package")
        document["run"]["acceptance_tests"] = "pytest tests/acceptance"
    edit_plan(repo, make_cli)
    assert "run.acceptance_tests must write JUnit XML to $ABA_REPORT_PATH" in _findings(repo)


def test_gate_with_an_unsafe_report_fails_without_its_contents(plan, monkeypatch):
    from aba.runtime import UnsafeReport

    workbench = FakeWorkbench(scripted=[passing(junit(("[S1] adds", "passed")))])

    def refuse(report_name):
        raise UnsafeReport(f"the report at {report_name} is a link (refused)")
    monkeypatch.setattr(workbench, "read_report", refuse)
    result = run_unit_test_gate(workbench, plan)
    assert not result.passed and "is a link (refused)" in result.summary


def test_scan_refuses_an_unsafe_scanner_report(monkeypatch):
    from aba.runtime import UnsafeReport
    from aba.verify import FinalCheckError, run_output_scan

    workbench = scan_workbench()

    def refuse(report_name):
        raise UnsafeReport(f"the report at {report_name} is a link (refused)")
    monkeypatch.setattr(workbench, "read_report", refuse)
    with pytest.raises(FinalCheckError, match="scanner report refused"):
        run_output_scan(workbench)
