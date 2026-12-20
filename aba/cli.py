"""The `aba` command: the user-facing edge. Parses arguments, calls the orchestrator, turns
outcomes into plain messages, exit codes, and a notification. No pipeline logic lives here."""

import argparse
import getpass
import importlib.metadata
import platform
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, TextIO

from aba.llm import ClaudeUnavailable, is_claude_signed_in
from aba.observability import BuildStatus, RunStateUnreadable, describe_build_status
from aba.orchestrator import DirtyWorkingTree, RunOutcome, UnblockRefused, run_plan, unblock
from aba.plan import (
    HASHED_DOCUMENT_DIRECTORIES,
    PLAN_FILE,
    PLAN_PATHS,
    STATE_FILE,
    WORKBENCH_DOCKERFILE,
    DescribedService,
    Plan,
    PlanChangedSinceApproval,
    PlanInvalid,
    PlanNotApproved,
    compute_plan_hash,
    describe_declared_changes,
    find_undeclared_changes,
    load_plan,
    stamp_approval,
)
from aba.policy_gate import ACCEPTANCE_TEST_DIRECTORY
from aba.repository import (
    ControlDirectory,
    GitCommandFailed,
    RunAlreadyActive,
    RunLock,
    default_control_root,
    find_last_approved_commit,
    is_run_active,
    HardenedGit,
    load_built_work,
    open_trusted_repository,
    run_lock_path,
)
from aba.run_state import ItemStatus, RunState, load_run_state
from aba.runtime import (
    COMPOSE_FILE,
    CliDockerClient,
    ComposeInvalid,
    default_project_name,
    minimal_docker_environment,
    ComposeStack,
    ComposeUnavailable,
    DockerClient,
    DockerUnavailable,
    ServiceFailedToStart,
    WorkbenchBuildFailed,
    WorkbenchDockerfileInvalid,
    build_base_image,
    require_compose_version,
    try_services,
)
from aba.verify import (
    IntegrityViolation, UntrustedRepository, acceptance_runner_files, check_compose_config, check_plan_files, describe_approval,
)


EXIT_DONE = 0
EXIT_ERROR = 1
EXIT_BLOCKED = 2
EXIT_USAGE_LIMIT = 3
EXIT_DOCKER_UNAVAILABLE = 4

_EXIT_CODES = {
    RunOutcome.ALL_ITEMS_DONE: EXIT_DONE,
    RunOutcome.BLOCKED: EXIT_BLOCKED,
    RunOutcome.USAGE_LIMIT: EXIT_USAGE_LIMIT,
    RunOutcome.DOCKER_UNAVAILABLE: EXIT_DOCKER_UNAVAILABLE,
}

# Refusals the user can act on from one line; anything else is a bug and keeps its traceback.
KNOWN_REFUSALS: tuple[type[Exception], ...] = (
    PlanNotApproved, PlanChangedSinceApproval, PlanInvalid, DirtyWorkingTree, UntrustedRepository,
    RunAlreadyActive, WorkbenchDockerfileInvalid, WorkbenchBuildFailed, UnblockRefused, ComposeInvalid,
    ComposeUnavailable, RunStateUnreadable, ServiceFailedToStart,
)

NOTIFICATION_TITLE = "ABA"
NOTIFICATION_MESSAGE_CHARACTERS = 200


# --- notifications ---

class Notifier(Protocol):
    """Tells the user, who has walked away, that a run stopped."""

    def notify(self, title: str, message: str) -> None: ...


class MacNotifier:
    """Terminal bell, plus a macOS notification. The message often carries agent-written text (a
    NEEDS_HUMAN reason), so it reaches AppleScript only as an argument (`argv`), never as script."""

    def __init__(self, run: Callable[..., object] = subprocess.run, stream: TextIO | None = None,
                 system: Callable[[], str] = platform.system):
        self._run = run
        self._stream = stream
        self._system = system

    def notify(self, title: str, message: str) -> None:
        stream = self._stream or sys.stderr
        stream.write("\a")
        stream.flush()
        if self._system() != "Darwin":
            return
        script = ["-e", "on run argv", "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
                  "-e", "end run"]
        try:
            self._run(["osascript", *script, title, message[:NOTIFICATION_MESSAGE_CHARACTERS]],
                      capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"aba: could not show a notification: {error}", file=sys.stderr)


# --- help ---

HELP_TEXT = """\
ABA builds an app from a plan you approve.

In Claude Code, opened in your app's folder:

  /aba:plan <idea>         Plan and build a new app
  /aba:feature <change>    Add, change, or remove something in an app ABA built
  /aba:resume              See where a build stands, and continue it
  /aba:help                Show this list

In a terminal, in your app's folder (the dot means "this folder"):

  aba start .              Run your finished app
  aba status .             See where the build stands
  aba run .                Build, or continue a build, without Claude Code open
  aba check .              Check the plan for problems
  aba approve .            Show what the plan would build, and approve it
  aba unblock . <item>     Let a stuck piece try again, after you've fixed the cause
  aba doctor               Check that this Mac is ready to build
  aba help                 Show this list

Add --help to a terminal command for its options, such as: aba check --help
"""


# --- commands ---

def main(argv: list[str] | None = None, notifier: Notifier | None = None) -> int:
    arguments = _parser().parse_args(argv)
    if arguments.command == "help":
        print(HELP_TEXT, end="")
        return EXIT_DONE
    if arguments.command == "doctor":
        return _doctor(arguments.build_image)
    repo = Path(arguments.repo).expanduser().resolve()
    try:
        if arguments.command == "run":
            return _run(repo, notifier or MacNotifier())
        if arguments.command == "start":
            return _start(repo)
        if arguments.command == "approve":
            return _approve(repo, arguments.yes, arguments.by, arguments.commit, arguments.dry_run)
        if arguments.command == "check":
            return _check(repo, arguments.start_services)
        if arguments.command == "status":
            return _status(repo, arguments.repo)
        return _unblock(repo, arguments.item)
    except KNOWN_REFUSALS as refusal:
        # Some carry a database's own output, whose lines are worth keeping.
        print("aba: " + "\n".join(_printable(line) for line in str(refusal).splitlines()), file=sys.stderr)
        return EXIT_ERROR
    except (GitCommandFailed, IntegrityViolation) as error:
        print(f"aba: {_printable(str(error))}", file=sys.stderr)
        return EXIT_ERROR
    except DockerUnavailable as error:
        print(f"aba: Docker isn't reachable ({error}). Start Docker Desktop, then try again.", file=sys.stderr)
        return EXIT_DOCKER_UNAVAILABLE


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="aba", description="Build an approved app plan with Claude Code agents.")
    parser.add_argument("--version", action="version", version=f"aba {aba_version()}")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("help", help="list every command, here and in Claude Code")
    doctor = commands.add_parser("doctor", help="check this Mac is ready to build (Docker, Compose, Claude Code)")
    doctor.add_argument("--build-image", action="store_true",
                        help="also build the workbench image now (several minutes, about 4 GB)")
    run = commands.add_parser("run", help="build (or resume building) the approved plan")
    run.add_argument("repo", help="the app's repo")
    start = commands.add_parser("start", help=f"check {COMPOSE_FILE}, then run docker compose up")
    start.add_argument("repo")
    status = commands.add_parser("status", help="where the build stands, and what to do next (read-only)")
    status.add_argument("repo")
    check = commands.add_parser("check", help="check the plan files before approving (read-only)")
    check.add_argument("repo")
    check.add_argument("--start-services", action="store_true",
                       help="also start the plan's databases and services in Docker to prove they work, then remove them")
    approve = commands.add_parser("approve", help="show what changed in the plan and record your approval")
    approve.add_argument("repo")
    approve.add_argument("--yes", action="store_true", help="approve without asking")
    approve.add_argument("--by", help="who approves (default: your user name)")
    approve.add_argument("--commit", action="store_true",
                         help="commit the planning files and the approval in one commit")
    approve.add_argument("--dry-run", action="store_true",
                         help="only show what would be approved (what changed, or the whole plan)")
    unblock_command = commands.add_parser("unblock", help="give a blocked item a fresh 3 rounds")
    unblock_command.add_argument("repo")
    unblock_command.add_argument("item")
    return parser


def _run(repo: Path, notifier: Notifier) -> int:
    try:
        outcome = run_plan(repo)
    except WorkbenchBuildFailed:
        # Unlike the other refusals, this can come an hour in, when the user has walked away.
        notifier.notify(NOTIFICATION_TITLE, "Stopped: the workbench image couldn't be built. See the terminal.")
        raise
    except ServiceFailedToStart:
        notifier.notify(NOTIFICATION_TITLE, "Stopped: a database or other service didn't start. See the terminal.")
        raise
    except KNOWN_REFUSALS:
        raise
    except DockerUnavailable as error:
        message = f"Docker isn't reachable ({error}). Start Docker Desktop, then run `aba run {repo}` again."
        print(f"aba: {message}", file=sys.stderr)
        notifier.notify(NOTIFICATION_TITLE, "Stopped: Docker isn't reachable.")
        return EXIT_DOCKER_UNAVAILABLE
    except GitCommandFailed as error:
        message = _printable(f"Stopped: {error}. Finished steps are committed. Fix the cause, then run `aba run {repo}` again.")
        print(f"aba: {message}", file=sys.stderr)
        notifier.notify(NOTIFICATION_TITLE, "Stopped: a git command failed. See the terminal.")
        return EXIT_ERROR
    except IntegrityViolation as violation:
        # Not a bug: something changed files only the user or ABA may change, so ABA won't go on.
        message = _printable(f"Stopped to be safe: {violation}. Finished steps are committed. See what changed with "
                             f"`git -C {repo} status --ignored`, then run `aba run {repo}` again.")
        print(f"aba: {message}", file=sys.stderr)
        notifier.notify(NOTIFICATION_TITLE, "Stopped: protected files changed unexpectedly. See the terminal.")
        return EXIT_ERROR
    except KeyboardInterrupt:
        raise  # the user is at the terminal
    except BaseException as error:
        notifier.notify(NOTIFICATION_TITLE, f"The run crashed: {type(error).__name__}")
        raise
    message = _printable(_outcome_message(repo, outcome))
    print(message)
    notifier.notify(NOTIFICATION_TITLE, message)
    return _EXIT_CODES[outcome]


def _outcome_message(repo: Path, outcome: RunOutcome) -> str:
    if outcome is RunOutcome.ALL_ITEMS_DONE:
        return f"Done: every scenario passes. Read aba/REPORT.md, then `aba start {repo}`."
    if outcome is RunOutcome.BLOCKED:
        state = load_run_state(repo)
        blocked = [(item_id, item.blocked_reason or "") for item_id, item in (state.items.items() if state else [])
                   if item.status is ItemStatus.BLOCKED]
        item_id, reason = blocked[0] if blocked else ("an item", "")
        return f"Blocked: {item_id} ({reason}). Read aba/BLOCKED.md, then `aba unblock {repo} {item_id}`."
    if outcome is RunOutcome.USAGE_LIMIT:
        return f"Stopped: the Claude usage limit was reached. Run `aba run {repo}` again once it resets."
    return f"Stopped: Docker isn't reachable. Start Docker Desktop, then run `aba run {repo}` again."


def _printable(text: str) -> str:
    """Agent-written text (a NEEDS_HUMAN reason) must not reach the terminal as escape sequences
    (OSC 52 writes the clipboard, others rewrite the screen)."""
    return "".join(character if character.isprintable() else " " for character in text)


def _start(repo: Path) -> int:
    """Validate, then run the stack in the foreground. Both use the same minimal environment (the
    user's shell secrets stay out of agent-written compose files), so `${VAR}` interpolation
    resolves identically in what was checked and what runs, and the same project name, so a
    `name:` in the file can't redirect either."""
    if not (repo / COMPOSE_FILE).is_file():
        print(f"aba: there is no {COMPOSE_FILE} in {repo}", file=sys.stderr)
        return EXIT_ERROR
    environment = minimal_docker_environment()
    project = default_project_name(repo)
    stack = ComposeStack(CliDockerClient(environment=environment), repo, project, None)
    stack.require_compose()
    findings = check_compose_config(stack.resolved_config(), repo)
    if findings:
        print(f"aba: refusing to run {COMPOSE_FILE}:", file=sys.stderr)
        for finding in findings:
            print(f"  - {finding}", file=sys.stderr)
        return EXIT_ERROR
    return run_in_foreground(["docker", "compose", "-f", str(stack.compose_file), "-p", project, "up", "--build"],
                             environment)


def run_in_foreground(arguments: list[str], environment: dict[str, str]) -> int:
    """Hand the terminal to the command (Ctrl-C stops it) and return its exit code."""
    try:
        return subprocess.run(arguments, env=environment, check=False).returncode
    except KeyboardInterrupt:
        return 130


# --- doctor ---

DOCKER_DESKTOP_URL = "https://www.docker.com/products/docker-desktop/"


def aba_version() -> str:
    return importlib.metadata.version("aba")


@dataclass(frozen=True)
class DoctorCheck:
    """One line of `aba doctor`: what was checked, whether it is ready, and the fix when it isn't."""

    name: str
    is_ready: bool
    detail: str


def _doctor(should_build_image: bool) -> int:
    print(f"aba {aba_version()}")
    checks = [_check_macos()]
    docker = CliDockerClient()
    docker_check = _check_docker(docker)
    checks.append(docker_check)
    if docker_check.is_ready:
        checks.append(_check_compose(docker))
    else:
        checks.append(DoctorCheck("Docker Compose", False, "not checked: Docker isn't reachable"))
    checks.append(_check_claude())
    if should_build_image:
        if all(check.is_ready for check in checks):
            print("building the workbench image (several minutes the first time)...", flush=True)
            checks.append(_build_workbench_image(docker))
        else:
            checks.append(DoctorCheck("Workbench image", False, "not built: fix the problems above first"))
    for check in checks:
        print(f"  {'ok' if check.is_ready else 'missing':8}{check.name}: {check.detail}")
    problems = sum(not check.is_ready for check in checks)
    if problems:
        print(f"{problems} problem(s); fix them and run aba doctor again.")
        return EXIT_ERROR
    print(f"ABA {aba_version()} is ready.")
    return EXIT_DONE


def _check_macos() -> DoctorCheck:
    if platform.system() == "Darwin":
        return DoctorCheck("macOS", True, platform.mac_ver()[0] or "yes")
    return DoctorCheck("macOS", False, f"ABA runs on macOS only for now (this is {platform.system()})")


def _check_docker(docker: DockerClient) -> DoctorCheck:
    try:
        result = docker.run(["version", "--format", "{{.Server.Version}}"], 30)
    except FileNotFoundError:
        return DoctorCheck("Docker", False, f"install Docker Desktop: {DOCKER_DESKTOP_URL}")
    except DockerUnavailable:
        return DoctorCheck("Docker", False, "start Docker Desktop and wait until it says it's running")
    if result.timed_out:
        return DoctorCheck("Docker", False, "Docker didn't answer in 30 s: is Docker Desktop still starting?")
    if not result.succeeded:
        return DoctorCheck("Docker", False, f"docker version failed: {result.stderr.strip()[-300:]}")
    return DoctorCheck("Docker", True, f"engine {result.stdout.strip()}")


def _check_compose(docker: DockerClient) -> DoctorCheck:
    try:
        return DoctorCheck("Docker Compose", True, require_compose_version(docker))
    except ComposeUnavailable as error:
        return DoctorCheck("Docker Compose", False, f"update Docker Desktop ({error})")


def _check_claude() -> DoctorCheck:
    try:
        if is_claude_signed_in():
            return DoctorCheck("Claude Code", True, "signed in")
        return DoctorCheck("Claude Code", False, "signed out: run claude auth login")
    except ClaudeUnavailable as error:
        return DoctorCheck("Claude Code", False, str(error))


def _build_workbench_image(docker: DockerClient) -> DoctorCheck:
    try:
        return DoctorCheck("Workbench image", True, build_base_image(docker))
    except WorkbenchBuildFailed as error:
        return DoctorCheck("Workbench image", False, f"the build failed; run aba doctor --build-image again. {str(error)[-300:]}")
    except DockerUnavailable:
        return DoctorCheck("Workbench image", False, "Docker stopped during the build; start it and run aba doctor --build-image")


_STATUS_EXIT_CODES = {BuildStatus.DONE: EXIT_DONE, BuildStatus.BLOCKED: EXIT_BLOCKED}


def _status(repo: Path, shown_repo: str) -> int:
    """Read-only: takes no lock, so it works while a build runs (and reports that it is running)."""
    status, text = describe_build_status(repo, is_run_active(run_lock_path(repo)), shown_repo)
    print(text)
    return _STATUS_EXIT_CODES.get(status, EXIT_ERROR)


def _check(repo: Path, is_service_trial_requested: bool = False) -> int:
    """Read-only, so no lock: it may run while a build is going, and it never changes the repo."""
    findings = check_plan_files(repo)
    if not findings and _readable_run_state(repo) is not None:
        git = open_trusted_repository(repo, ControlDirectory(default_control_root(repo), repo)).git
        findings, declared = _effect_on_finished_app(repo, git)
        _print_declared_changes(declared)
    if findings:
        print(f"aba check: {len(findings)} problem(s) in {repo}:", file=sys.stderr)
        for finding in findings:
            print(f"  - {finding}", file=sys.stderr)
        return EXIT_ERROR
    if is_service_trial_requested:
        _try_services(repo, load_plan(repo))
    status = describe_approval(repo)
    print(f"The plan passes every check. {status}")
    if not status.startswith("Approved"):
        print(f"Next: commit, then `aba approve {repo}`.")
    return EXIT_DONE


def _try_services(repo: Path, plan: Plan) -> None:
    if not plan.services:
        print("The plan uses no database or other service, so there is nothing to start.")
        return
    names = ", ".join(service.name for service in plan.services)
    print(f"Starting {names} (the first time, Docker downloads the image)...", flush=True)
    # Whoever asked may give up on a long download: end through `finally`, so nothing is left running.
    previous_handler = signal.signal(signal.SIGTERM, lambda number, frame: sys.exit(EXIT_ERROR))
    try:
        try_services(CliDockerClient(), repo, plan.services)
    finally:
        signal.signal(signal.SIGTERM, previous_handler)
    print(f"Started and answering: {names}. Removed again.")


def _print_described_services(plan: Plan) -> None:
    described = [service for service in plan.services if isinstance(service, DescribedService)]
    if described:
        print("Docker images this plan runs while building:\n\n"
              + "\n".join(f"- {service.name}: {service.image}" for service in described) + "\n")


def _effect_on_finished_app(repo: Path, git: HardenedGit) -> tuple[list[str], list[str]]:
    """(problems: finished work altered without saying so, what the new items say they change)."""
    state = _readable_run_state(repo)
    if state is None:
        return [], []  # nothing built, and maybe no commits yet
    plan, built = load_plan(repo), load_built_work(git, state)
    return find_undeclared_changes(built, plan), describe_declared_changes(built, plan)


def _readable_run_state(repo: Path) -> RunState | None:
    try:
        return load_run_state(repo)
    except ValueError as error:
        raise RunStateUnreadable(f"{STATE_FILE} can't be read: {str(error).splitlines()[0]}") from error


def _print_declared_changes(declared: list[str]) -> None:
    if declared:
        print("This changes what the app does today:\n\n" + "\n".join(f"- {change}" for change in declared) + "\n")


def _approve(repo: Path, yes: bool, by: str | None, is_commit_requested: bool = False, is_dry_run: bool = False,
             is_terminal: Callable[[], bool] = sys.stdin.isatty, ask: Callable[[str], str] = input) -> int:
    control = ControlDirectory(default_control_root(repo), repo).create()
    with RunLock(run_lock_path(repo)):
        trusted = open_trusted_repository(repo, control)
        git = trusted.git
        plan = load_plan(repo)  # refuses an invalid plan before showing anything
        if is_commit_requested:
            _refuse_changes_outside_planning_files(git.changed_files())
        if plan.approved is not None and plan.approved.plan_hash == compute_plan_hash(repo):
            print(f"The plan is already approved (by {plan.approved.by} at {plan.approved.at}); nothing changed.")
            if is_commit_requested and git.is_dirty():
                git.commit_all(f"Approve plan (by {plan.approved.by})")
                print(f"Committed. Run `aba run {repo}`.")
            return EXIT_DONE
        undeclared, declared = _effect_on_finished_app(repo, git)
        if undeclared:
            raise PlanInvalid("; ".join(undeclared))
        commit = find_last_approved_commit(git, repo, plan.approved.plan_hash) if plan.approved else None
        if commit is not None:
            print(f"Changes since the plan was last approved (commit {commit[:12]}):\n")
            print(git.diff_against(commit, PLAN_PATHS) or "(only the approval block differs)")
        else:
            print("No approved version of the plan is in git history. The whole plan:\n")
            print(_plan_files_text(repo))
        _print_declared_changes(declared)
        _print_described_services(plan)
        if is_dry_run:
            print("\nNot approved (dry run).")
            return EXIT_DONE
        if not yes:
            if not is_terminal():
                print("aba: not a terminal; pass --yes to approve without asking", file=sys.stderr)
                return EXIT_ERROR
            if ask("Approve this plan? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Not approved.")
                return EXIT_ERROR
        approval = stamp_approval(repo, by or getpass.getuser(), datetime.now(timezone.utc))
        if is_commit_requested:
            trusted.guard.accept_current()  # the stamp is ABA's own write
            git.commit_all(f"Approve plan (by {approval.by})")
            print(f"Approved by {approval.by} and committed. Run `aba run {repo}`.")
            return EXIT_DONE
    print(f"Approved by {approval.by}. Commit it, then run `aba run {repo}`.")
    return EXIT_DONE


# Planning writes these; `--commit` commits them and refuses anything else, so nothing unrelated is
# swept into the approval commit (and `aba run`, which needs a clean tree, isn't left blocked).
PLANNING_FILES: frozenset[str] = frozenset({PLAN_FILE.as_posix(), WORKBENCH_DOCKERFILE.as_posix(), ".gitignore"})


def _is_planning_file(relative_path: str) -> bool:
    if relative_path in PLANNING_FILES:
        return True
    if any(relative_path.startswith(f"{directory.as_posix()}/") for directory in HASHED_DOCUMENT_DIRECTORIES):
        return True
    # The acceptance runner configuration: files directly in tests/acceptance/, not item folders.
    return relative_path.rpartition("/")[0] == ACCEPTANCE_TEST_DIRECTORY


def _refuse_changes_outside_planning_files(changed: list[str]) -> None:
    others = [path for path in changed if not _is_planning_file(path)]
    if others:
        raise DirtyWorkingTree(
            "only planning files can be committed with --commit; commit, remove, or .gitignore these first: "
            + ", ".join(others[:10])
        )


def _plan_files_text(repo: Path) -> str:
    parts = []
    for relative in PLAN_PATHS:
        path = repo / relative
        files = sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else ([path] if path.is_file() else [])
        for file in files:
            parts.append(f"=== {file.relative_to(repo)} ===\n{file.read_text(encoding='utf-8', errors='replace')}")
    # Not part of the approval hash (agents are kept out of it at run time), but it decides how the
    # app is started and tested, so the user sees it before approving.
    for name, text in acceptance_runner_files(repo).items():
        parts.append(f"=== {ACCEPTANCE_TEST_DIRECTORY}/{name} (runner configuration) ===\n{text}")
    return "\n".join(parts) if parts else f"(no {PLAN_FILE})"


def _unblock(repo: Path, item_id: str) -> int:
    unblock(repo, item_id)
    print(f"Unblocked {item_id}: it gets a fresh 3 rounds. Run `aba run {repo}` to continue.")
    return EXIT_DONE


if __name__ == "__main__":
    sys.exit(main())
