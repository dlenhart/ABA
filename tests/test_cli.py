"""The `aba` command: exit codes, messages, notifications, approve, start, unblock."""

import io
import json
import pytest
from pathlib import Path

import aba.cli as cli
from aba.orchestrator import DirtyWorkingTree, RunOutcome
from aba.plan import PlanNotApproved, load_plan, require_approved_plan
from aba.runtime import DockerResult, DockerUnavailable
from tests.helpers import approve_plan, copy_valid_plan_repo, make_checkable_repo, run_git


class RecordingNotifier:
    def __init__(self):
        self.messages: list[tuple[str, str]] = []

    def notify(self, title, message):
        self.messages.append((title, message))


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    import aba.orchestrator as orchestrator

    monkeypatch.setattr(cli, "default_control_root", lambda repo_root: tmp_path / "control")
    monkeypatch.setattr(orchestrator, "default_control_root", lambda repo_root: tmp_path / "control")
    repo = copy_valid_plan_repo(tmp_path / "repo").resolve()
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "plan")
    return repo


# --- run ---


@pytest.mark.parametrize("outcome, code", [
    (RunOutcome.ALL_ITEMS_DONE, 0), (RunOutcome.BLOCKED, 2), (RunOutcome.USAGE_LIMIT, 3),
    (RunOutcome.DOCKER_UNAVAILABLE, 4),
])
def test_exit_code_per_outcome(repo, monkeypatch, outcome, code):
    monkeypatch.setattr(cli, "run_plan", lambda path: outcome)
    notifier = RecordingNotifier()
    assert cli.main(["run", str(repo)], notifier) == code
    assert len(notifier.messages) == 1


def test_known_refusal_prints_one_line(repo, monkeypatch, capsys):
    def refuse(path):
        raise PlanNotApproved("aba/plan.yaml has not been approved")

    monkeypatch.setattr(cli, "run_plan", refuse)
    notifier = RecordingNotifier()
    assert cli.main(["run", str(repo)], notifier) == 1
    assert capsys.readouterr().err == "aba: aba/plan.yaml has not been approved\n"
    assert notifier.messages == []


def test_docker_unavailable_at_start_exits_4(repo, monkeypatch):
    def unreachable(path):
        raise DockerUnavailable("Cannot connect to the Docker daemon")

    monkeypatch.setattr(cli, "run_plan", unreachable)
    notifier = RecordingNotifier()
    assert cli.main(["run", str(repo)], notifier) == 4
    assert notifier.messages == [("ABA", "Stopped: Docker isn't reachable.")]


def test_unexpected_error_notifies_and_raises(repo, monkeypatch):
    def crash(path):
        raise KeyError("bug")

    monkeypatch.setattr(cli, "run_plan", crash)
    notifier = RecordingNotifier()
    with pytest.raises(KeyError):
        cli.main(["run", str(repo)], notifier)
    assert notifier.messages == [("ABA", "The run crashed: KeyError")]


def test_blocked_message_names_item_and_next_step(repo, monkeypatch, capsys):
    from aba.run_state import ItemState, ItemStatus, RunState, save_run_state

    save_run_state(repo, RunState(run_id="r", items={"I1": ItemState(status=ItemStatus.BLOCKED, round=3,
                                                                     blocked_reason="round limit")}))
    monkeypatch.setattr(cli, "run_plan", lambda path: RunOutcome.BLOCKED)
    cli.main(["run", str(repo)], RecordingNotifier())
    assert f"Blocked: I1 (round limit). Read aba/BLOCKED.md, then `aba unblock {repo} I1`." in capsys.readouterr().out


# --- notifications ---


def test_notification_text_is_an_argument_not_script():
    calls = []
    notifier = MacNotifierFor(calls)
    hostile = 'I1 is blocked: "; do shell script "touch /tmp/x'
    notifier.notify("ABA", hostile)
    argv = calls[0]
    assert argv[0] == "osascript" and argv[-1] == hostile and argv[-2] == "ABA"
    scripts = [argv[index + 1] for index, part in enumerate(argv) if part == "-e"]
    assert scripts == ["on run argv", "display notification (item 2 of argv) with title (item 1 of argv)", "end run"]
    assert all("touch" not in script for script in scripts)


def MacNotifierFor(calls, system="Darwin", fail=False):
    def run(argv, **kwargs):
        if fail:
            raise OSError("osascript missing")
        calls.append(argv)

    return cli.MacNotifier(run=run, stream=io.StringIO(), system=lambda: system)


def test_notifier_rings_bell_and_skips_osascript_off_mac():
    calls = []
    stream = io.StringIO()
    cli.MacNotifier(run=lambda argv, **kwargs: calls.append(argv), stream=stream, system=lambda: "Linux").notify("ABA", "x")
    assert stream.getvalue() == "\a" and calls == []


def test_notifier_failure_does_not_raise(capsys):
    MacNotifierFor([], fail=True).notify("ABA", "done")
    assert "could not show a notification" in capsys.readouterr().err


def test_long_message_is_truncated():
    calls = []
    MacNotifierFor(calls).notify("ABA", "x" * 500)
    assert len(calls[0][-1]) == 200


# --- approve ---


def test_approve_first_time_shows_whole_plan(repo, capsys):
    assert cli.main(["approve", str(repo), "--yes", "--by", "drew"]) == 0
    output = capsys.readouterr().out
    assert "No approved version of the plan is in git history" in output
    assert "=== aba/plan.yaml ===" in output and "=== docs/product/spec.md ===" in output
    assert require_approved_plan(repo).approved.by == "drew"


def test_approve_with_yes_stamps_and_shows_diff(repo, capsys):
    approve_plan(repo)
    run_git(repo, "commit", "-q", "-am", "approved")
    spec = repo / "docs" / "product" / "spec.md"
    spec.write_text(spec.read_text() + "\nRecipes have photos.\n")
    assert cli.main(["approve", str(repo), "--yes", "--by", "drew"]) == 0
    output = capsys.readouterr().out
    assert "Changes since the plan was last approved" in output and "+Recipes have photos." in output
    assert require_approved_plan(repo).approved.by == "drew"


def test_approve_without_tty_or_yes_refuses(repo, capsys):
    assert cli._approve(repo, yes=False, by="drew", is_terminal=lambda: False) == 1
    assert "pass --yes" in capsys.readouterr().err
    assert load_plan(repo).approved is None


def test_approve_asks_and_respects_no(repo):
    assert cli._approve(repo, yes=False, by="drew", is_terminal=lambda: True, ask=lambda prompt: "n") == 1
    assert load_plan(repo).approved is None
    assert cli._approve(repo, yes=False, by="drew", is_terminal=lambda: True, ask=lambda prompt: "y") == 0
    assert load_plan(repo).approved.by == "drew"


def test_approve_when_nothing_changed(repo, capsys):
    approve_plan(repo)
    assert cli.main(["approve", str(repo), "--yes"]) == 0
    assert "already approved" in capsys.readouterr().out


# --- start ---


class StartDocker:
    """Stands in for CliDockerClient in `aba start`, recording the environment it was given."""

    environments: list = []
    resolved: dict = {}

    def __init__(self, environment=None):
        StartDocker.environments.append(environment)

    def run(self, arguments, timeout_seconds, stdin=None):
        if arguments[:2] == ["compose", "version"]:
            return DockerResult(0, "5.1.1\n", "", False)
        return DockerResult(0, json.dumps(StartDocker.resolved), "", False)


@pytest.fixture()
def start_harness(repo, monkeypatch):
    (repo / "docker-compose.yml").write_text("services: {}\n")
    StartDocker.environments = []
    StartDocker.resolved = {"services": {"web": {"image": "nginx", "ports": [{"target": 80, "published": "8080"}]}}}
    foreground = []
    monkeypatch.setattr(cli, "CliDockerClient", StartDocker)
    monkeypatch.setattr(cli, "run_in_foreground", lambda arguments, environment: foreground.append((arguments, environment)) or 0)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    return repo, foreground


def test_start_validates_and_runs_with_same_environment(start_harness):
    repo, foreground = start_harness
    assert cli.main(["start", str(repo)]) == 0
    arguments, environment = foreground[0]
    assert arguments == ["docker", "compose", "-f", str(repo / "docker-compose.yml"), "-p", "repo", "up", "--build"]
    assert StartDocker.environments == [environment]
    assert "GITHUB_TOKEN" not in environment and "PATH" in environment


def test_start_refuses_invalid_compose_without_up(start_harness, capsys):
    repo, foreground = start_harness
    StartDocker.resolved["services"]["web"]["privileged"] = True
    assert cli.main(["start", str(repo)]) == 1
    assert foreground == []
    assert "services.web.privileged is not allowed" in capsys.readouterr().err


def test_start_without_compose_file(repo, capsys):
    assert cli.main(["start", str(repo)]) == 1
    assert "there is no docker-compose.yml" in capsys.readouterr().err


# --- unblock ---


def test_blocked_message_strips_escape_sequences(repo, monkeypatch, capsys):
    from aba.run_state import ItemState, ItemStatus, RunState, save_run_state

    hostile = "needs human: \x1b]52;c;ZWNobyBwd25lZA==\x07 a key"
    save_run_state(repo, RunState(run_id="r", items={"I1": ItemState(status=ItemStatus.BLOCKED, round=1,
                                                                     blocked_reason=hostile)}))
    monkeypatch.setattr(cli, "run_plan", lambda path: RunOutcome.BLOCKED)
    notifier = RecordingNotifier()
    cli.main(["run", str(repo)], notifier)
    output = capsys.readouterr().out
    assert "\x1b" not in output and "\x07" not in output and "a key" in output
    assert "\x1b" not in notifier.messages[0][1]


def test_unblock_prints_next_step(repo, monkeypatch, capsys):
    monkeypatch.setattr(cli, "unblock", lambda path, item_id: None)
    assert cli.main(["unblock", str(repo), "I1"]) == 0
    assert f"Unblocked I1: it gets a fresh 3 rounds. Run `aba run {repo}` to continue." in capsys.readouterr().out


def test_unblock_refusal_is_one_line(repo, monkeypatch, capsys):
    def dirty(path, item_id):
        raise DirtyWorkingTree("commit your changes before unblocking")

    monkeypatch.setattr(cli, "unblock", dirty)
    assert cli.main(["unblock", str(repo), "I1"]) == 1
    assert capsys.readouterr().err == "aba: commit your changes before unblocking\n"


# --- check ---


def test_check_exit_codes_and_output(tmp_path, capsys):
    repo = make_checkable_repo(tmp_path / "ready").resolve()
    assert cli.main(["check", str(repo)]) == 0
    output = capsys.readouterr().out
    assert "The plan passes every check. Not approved yet." in output
    assert f"Next: commit, then `aba approve {repo}`." in output

    (repo / "docs/product/spec.md").unlink()
    (repo / "tests/acceptance/playwright.config.ts").unlink()
    assert cli.main(["check", str(repo)]) == 1
    error = capsys.readouterr().err
    assert error.startswith(f"aba check: 2 problem(s) in {repo}:\n")
    assert "  - docs/product/spec.md is missing or empty\n" in error
    assert "  - tests/acceptance/ has no runner configuration" in error


def test_check_of_an_approved_plan_names_no_next_step(tmp_path, capsys):
    repo = make_checkable_repo(tmp_path / "approved").resolve()
    approve_plan(repo)
    assert cli.main(["check", str(repo)]) == 0
    output = capsys.readouterr().out
    assert "unchanged since." in output and "aba approve" not in output


def test_approve_first_time_shows_the_runner_configuration(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "default_control_root", lambda repo_root: tmp_path / "control")
    repo = make_checkable_repo(tmp_path / "repo").resolve()
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "plan")
    assert cli.main(["approve", str(repo), "--yes", "--by", "tester"]) == 0
    assert "=== tests/acceptance/playwright.config.ts (runner configuration) ===" in capsys.readouterr().out


# --- approve --commit ---


@pytest.fixture()
def planned_repo(tmp_path, monkeypatch):
    """A freshly planned app: planning files written, nothing committed yet."""
    monkeypatch.setattr(cli, "default_control_root", lambda repo_root: tmp_path / "control")
    return make_checkable_repo(tmp_path / "planned").resolve()


def test_approve_commit_stamps_and_commits_the_planning_files(planned_repo, capsys):
    (planned_repo / ".gitignore").write_text(".claude/settings.local.json\n")
    assert cli.main(["approve", str(planned_repo), "--yes", "--commit", "--by", "tester"]) == 0
    assert "Approved by tester and committed." in capsys.readouterr().out
    assert require_approved_plan(planned_repo).approved.by == "tester"
    assert run_git(planned_repo, "status", "--porcelain") == ""
    assert run_git(planned_repo, "log", "--format=%s").splitlines() == ["Approve plan (by tester)"]


def test_approve_commit_refuses_files_outside_planning_and_stamps_nothing(planned_repo, capsys):
    (planned_repo / "notes.txt").write_text("scratch")
    (planned_repo / "tests/acceptance/I1").mkdir()
    (planned_repo / "tests/acceptance/I1/test_early.py").write_text("")
    assert cli.main(["approve", str(planned_repo), "--yes", "--commit", "--by", "tester"]) == 1
    error = capsys.readouterr().err
    assert "notes.txt" in error and "tests/acceptance/I1/test_early.py" in error
    assert load_plan(planned_repo).approved is None


def test_approve_commit_commits_an_already_approved_plan(planned_repo, capsys):
    assert cli.main(["approve", str(planned_repo), "--yes", "--by", "tester"]) == 0
    assert cli.main(["approve", str(planned_repo), "--yes", "--commit"]) == 0
    assert "Committed." in capsys.readouterr().out
    assert run_git(planned_repo, "status", "--porcelain") == ""
