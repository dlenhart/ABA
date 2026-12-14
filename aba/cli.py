"""The `aba` command: the user-facing edge. Parses arguments, calls the orchestrator, turns
outcomes into plain messages, exit codes, and a notification. No pipeline logic lives here."""

import argparse
import getpass
import platform
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, TextIO

from aba.orchestrator import DirtyWorkingTree, RunOutcome, UnblockRefused, run_plan, unblock
from aba.plan import (
    PLAN_FILE,
    PLAN_PATHS,
    PlanChangedSinceApproval,
    PlanInvalid,
    PlanNotApproved,
    compute_plan_hash,
    load_plan,
    stamp_approval,
)
from aba.repository import (
    ControlDirectory,
    RunAlreadyActive,
    RunLock,
    default_control_root,
    find_last_approved_commit,
    open_trusted_repository,
    run_lock_path,
)
from aba.run_state import ItemStatus, load_run_state
from aba.runtime import (
    COMPOSE_FILE,
    CliDockerClient,
    ComposeInvalid,
    default_project_name,
    minimal_docker_environment,
    ComposeStack,
    ComposeUnavailable,
    DockerUnavailable,
    WorkbenchBuildFailed,
    WorkbenchDockerfileInvalid,
)
from aba.verify import UntrustedRepository, check_compose_config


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
    ComposeUnavailable,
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


# --- commands ---

def main(argv: list[str] | None = None, notifier: Notifier | None = None) -> int:
    arguments = _parser().parse_args(argv)
    repo = Path(arguments.repo).expanduser().resolve()
    try:
        if arguments.command == "run":
            return _run(repo, notifier or MacNotifier())
        if arguments.command == "start":
            return _start(repo)
        if arguments.command == "approve":
            return _approve(repo, arguments.yes, arguments.by)
        return _unblock(repo, arguments.item)
    except KNOWN_REFUSALS as refusal:
        print(f"aba: {refusal}", file=sys.stderr)
        return EXIT_ERROR


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="aba", description="Build an approved app plan with Claude Code agents.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="build (or resume building) the approved plan")
    run.add_argument("repo", help="the app's repo")
    start = commands.add_parser("start", help=f"check {COMPOSE_FILE}, then run docker compose up")
    start.add_argument("repo")
    approve = commands.add_parser("approve", help="show what changed in the plan and record your approval")
    approve.add_argument("repo")
    approve.add_argument("--yes", action="store_true", help="approve without asking")
    approve.add_argument("--by", help="who approves (default: your user name)")
    unblock_command = commands.add_parser("unblock", help="give a blocked item a fresh 3 rounds")
    unblock_command.add_argument("repo")
    unblock_command.add_argument("item")
    return parser


def _run(repo: Path, notifier: Notifier) -> int:
    try:
        outcome = run_plan(repo)
    except KNOWN_REFUSALS:
        raise
    except DockerUnavailable as error:
        message = f"Docker isn't reachable ({error}). Start Docker Desktop, then run `aba run {repo}` again."
        print(f"aba: {message}", file=sys.stderr)
        notifier.notify(NOTIFICATION_TITLE, "Stopped: Docker isn't reachable.")
        return EXIT_DOCKER_UNAVAILABLE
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


def _approve(repo: Path, yes: bool, by: str | None, is_terminal: Callable[[], bool] = sys.stdin.isatty,
             ask: Callable[[str], str] = input) -> int:
    control = ControlDirectory(default_control_root(repo), repo).create()
    with RunLock(run_lock_path(repo)):
        git = open_trusted_repository(repo, control).git
        plan = load_plan(repo)  # refuses an invalid plan before showing anything
        if plan.approved is not None and plan.approved.plan_hash == compute_plan_hash(repo):
            print(f"The plan is already approved (by {plan.approved.by} at {plan.approved.at}); nothing changed.")
            return EXIT_DONE
        commit = find_last_approved_commit(git, repo, plan.approved.plan_hash) if plan.approved else None
        if commit is not None:
            print(f"Changes since the plan was last approved (commit {commit[:12]}):\n")
            print(git.diff_against(commit, PLAN_PATHS) or "(only the approval block differs)")
        else:
            print("No approved version of the plan is in git history. The whole plan:\n")
            print(_plan_files_text(repo))
        if not yes:
            if not is_terminal():
                print("aba: not a terminal; pass --yes to approve without asking", file=sys.stderr)
                return EXIT_ERROR
            if ask("Approve this plan? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Not approved.")
                return EXIT_ERROR
        approval = stamp_approval(repo, by or getpass.getuser(), datetime.now(timezone.utc))
    print(f"Approved by {approval.by}. Commit it, then run `aba run {repo}`.")
    return EXIT_DONE


def _plan_files_text(repo: Path) -> str:
    parts = []
    for relative in PLAN_PATHS:
        path = repo / relative
        files = sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else ([path] if path.is_file() else [])
        for file in files:
            parts.append(f"=== {file.relative_to(repo)} ===\n{file.read_text(encoding='utf-8', errors='replace')}")
    return "\n".join(parts) if parts else f"(no {PLAN_FILE})"


def _unblock(repo: Path, item_id: str) -> int:
    unblock(repo, item_id)
    print(f"Unblocked {item_id}: it gets a fresh 3 rounds. Run `aba run {repo}` to continue.")
    return EXIT_DONE


if __name__ == "__main__":
    sys.exit(main())
