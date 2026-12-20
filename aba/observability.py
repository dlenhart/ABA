"""Observability: a record of every agent call and a summary of each run."""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from pydantic import BaseModel, ConfigDict
from typing import TYPE_CHECKING

from aba.llm import ClaudeResult
from aba.plan import FINAL_ITEM_ID, compute_plan_hash, load_plan
from aba.run_state import ItemStatus, load_run_state

if TYPE_CHECKING:  # only for annotations; keeps this module free of the orchestrator's imports
    from aba.plan import Plan
    from aba.run_state import RunState
    from aba.verify import FinalCheckResult


# --- call log ---
# One JSON line per agent call, plus the exact prompt and instructions each call was given.

CALLS_FILE = "calls.jsonl"
PROMPTS_DIRECTORY = "prompts"


class CallRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    item_id: str
    round: int
    role: str
    started_at: datetime
    duration_seconds: float
    exit_code: int | None
    is_error: bool
    is_usage_limit: bool
    turns: int | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None
    models: tuple[str, ...]
    denied_tools: tuple[str, ...]
    status_line: str | None
    outcome: str
    error: str | None = None
    denials: tuple[str, ...] = ()  # "<tool>: <input>" for each refused call, to see what was tried


def record_for_failed_call(
    *, run_id: str, item_id: str, round: int, role: str, started_at: datetime,
    duration_seconds: float, error: str, outcome: str,
) -> CallRecord:
    """A record for a call that produced no result (timeout, unreadable output)."""
    return CallRecord(
        run_id=run_id, item_id=item_id, round=round, role=role, started_at=started_at,
        duration_seconds=duration_seconds, exit_code=None, is_error=True, is_usage_limit=False,
        turns=None, input_tokens=None, output_tokens=None, cost_usd=None, models=(), denied_tools=(),
        status_line=None, outcome=outcome, error=error[:1000],
    )


def record_from_result(
    *,
    run_id: str,
    item_id: str,
    round: int,
    role: str,
    started_at: datetime,
    duration_seconds: float,
    result: ClaudeResult,
    status_line: str | None,
    outcome: str,
) -> CallRecord:
    """Build a record from what `claude -p --output-format json` returned. Missing fields stay None."""
    raw = result.raw
    usage = raw.get("usage") or {}
    return CallRecord(
        run_id=run_id,
        item_id=item_id,
        round=round,
        role=role,
        started_at=started_at,
        duration_seconds=duration_seconds,
        exit_code=result.exit_code,
        is_error=result.is_error,
        is_usage_limit=result.is_usage_limit,
        turns=raw.get("num_turns"),
        input_tokens=usage.get("input_tokens"),
        output_tokens=usage.get("output_tokens"),
        cost_usd=raw.get("total_cost_usd"),
        models=tuple((raw.get("modelUsage") or {}).keys()),
        denied_tools=tuple(denial.get("tool_name", "?") for denial in raw.get("permission_denials") or []),
        denials=tuple(
            f"{denial.get('tool_name', '?')}: {_describe_input(denial.get('tool_input'))}"
            for denial in raw.get("permission_denials") or []
        ),
        status_line=status_line,
        outcome=outcome,
    )


def _describe_input(tool_input: object) -> str:
    if isinstance(tool_input, dict):
        tool_input = tool_input.get("command") or tool_input.get("file_path") or tool_input
    return str(tool_input)[:300]


class CallLog:
    """Append-only log of a run's agent calls, with the prompt each call was sent."""

    def __init__(self, run_directory: Path):
        self._directory = run_directory
        self._calls = run_directory / CALLS_FILE

    @property
    def directory(self) -> Path:
        return self._directory

    def append(self, record: CallRecord) -> None:
        self._directory.mkdir(parents=True, exist_ok=True)
        with self._calls.open("a", encoding="utf-8") as calls:
            calls.write(record.model_dump_json() + "\n")
            calls.flush()

    def save_prompt(self, role: str, prompt: str, instructions_reference: str) -> Path:
        """Save the next call's prompt; numbered by the prompts already saved, so a call that left
        no record never has its prompt overwritten.

        The instructions file isn't copied here: it contains the user's private CLAUDE.md, and this
        directory is committed to the app's repo. `instructions_reference` says where it's archived."""
        directory = self._directory / PROMPTS_DIRECTORY
        directory.mkdir(parents=True, exist_ok=True)
        index = len(list(directory.glob("*.md"))) + 1
        path = directory / f"{index:04d}-{role}.md"
        path.write_text(f"{prompt}\n\n---\nInstructions: {instructions_reference}\n", encoding="utf-8")
        return path

    def records(self) -> list[CallRecord]:
        if not self._calls.exists():
            return []
        lines = self._calls.read_text(encoding="utf-8").splitlines()
        records = []
        for number, line in enumerate(lines, start=1):
            try:
                records.append(CallRecord.model_validate_json(line))
            except ValueError as error:
                raise ValueError(f"{self._calls} line {number} is not a call record: {error}") from error
        return records


# --- run summary ---
# Summarizes a run's call log for REPORT.md and BLOCKED.md.

@dataclass(frozen=True)
class ItemSummary:
    item_id: str
    rounds_used: int
    calls: int


@dataclass(frozen=True)
class RoleSummary:
    role: str
    calls: int
    total_seconds: float
    total_cost_usd: float


@dataclass(frozen=True)
class RunSummary:
    items: tuple[ItemSummary, ...]
    roles: tuple[RoleSummary, ...]
    total_denials: int
    usage_limit_stops: int


def summarize(records: list[CallRecord]) -> RunSummary:
    by_item: dict[str, list[CallRecord]] = defaultdict(list)
    by_role: dict[str, list[CallRecord]] = defaultdict(list)
    for record in records:
        by_item[record.item_id].append(record)
        by_role[record.role].append(record)
    items = tuple(
        ItemSummary(item_id, max(r.round for r in calls), len(calls))
        for item_id, calls in by_item.items()
    )
    roles = tuple(
        RoleSummary(
            role,
            len(calls),
            round(sum(r.duration_seconds for r in calls), 1),
            round(sum(r.cost_usd or 0.0 for r in calls), 4),
        )
        for role, calls in by_role.items()
    )
    return RunSummary(
        items=items,
        roles=roles,
        total_denials=sum(len(r.denied_tools) for r in records),
        usage_limit_stops=sum(1 for r in records if r.is_usage_limit),
    )


def render_run_summary(summary: RunSummary) -> str:
    lines = ["## Run summary", "", "| Item | Rounds | Agent calls |", "|---|---|---|"]
    lines += [f"| {i.item_id} | {i.rounds_used} | {i.calls} |" for i in summary.items]
    lines += ["", "| Role | Calls | Seconds | Cost (USD, estimate) |", "|---|---|---|---|"]
    lines += [f"| {r.role} | {r.calls} | {r.total_seconds} | {r.total_cost_usd} |" for r in summary.roles]
    lines += ["", f"Permission denials: {summary.total_denials}. Usage-limit stops: {summary.usage_limit_stops}."]
    return "\n".join(lines) + "\n"


# --- round records ---
# Reads back the findings files the driver writes (aba/rounds/<item>/*.md) for BLOCKED.md.

_ROUND_HEADER = re.compile(r"^# (?P<item>\S+) round (?P<round>\d+): (?P<step>[a-z-]+) -> (?P<outcome>\S+)\s*$")
_FINAL_MESSAGE_HEADING = "## Agent's final message"
_STEP_ORDER = ("baseline", "coder", "reviewer", "qa", "test-review", "final-check")


@dataclass(frozen=True)
class RoundRecord:
    round: int
    step: str
    outcome: str
    reason: str
    final_message: str


def read_round_records(directory: Path) -> list[RoundRecord]:
    """Every findings file directly in `directory`, in the order the steps ran."""
    if not directory.is_dir():
        return []
    records: list[tuple[tuple, RoundRecord]] = []
    for path in directory.glob("*.md"):
        text = path.read_text(encoding="utf-8")
        header = _ROUND_HEADER.match(text.splitlines()[0] if text else "")
        if header is None:
            continue
        reason = next((line.removeprefix("Reason: ") for line in text.splitlines() if line.startswith("Reason: ")), "")
        _, _, message = text.partition(_FINAL_MESSAGE_HEADING)
        record = RoundRecord(int(header["round"]), header["step"], header["outcome"], reason, message.strip())
        step_index = _STEP_ORDER.index(record.step) if record.step in _STEP_ORDER else len(_STEP_ORDER)
        records.append(((record.round, step_index, path.name), record))
    return [record for _, record in sorted(records, key=lambda pair: pair[0])]


# --- BLOCKED.md and REPORT.md ---
# Plain-language accounts of how a run stopped, committed with the transition that caused them.

CODER_ACCOUNT_CHARACTERS = 3000
GUIDANCE_HEADING = "## Your guidance"


def render_blocked(item_id: str, reason: str, rounds: list[RoundRecord], summary: RunSummary, repo_name: str) -> str:
    lines = [f"# ABA stopped: {item_id} is blocked", "", f"**Why:** {reason}", "", "## What was tried", ""]
    if rounds:
        lines += ["| Round | Step | Outcome | Reason |", "|---|---|---|---|"]
        lines += [f"| {r.round} | {r.step} | {r.outcome} | {_cell(r.reason)} |" for r in rounds]
    else:
        lines.append("No step finished before the block.")
    coder_messages = [r.final_message for r in rounds if r.step == "coder" and r.final_message]
    if coder_messages:
        account = coder_messages[-1]
        if len(account) > CODER_ACCOUNT_CHARACTERS:
            account = account[:CODER_ACCOUNT_CHARACTERS] + "\n\n[...cut; the full message is in the round files]"
        lines += ["", "## The coder's last account", "", account]
    lines += ["", "## What is needed from you", "", _what_is_needed(item_id, reason), "",
              "## How to continue", "",
              "1. Fix what's needed: edit the code (and commit), or edit the plan and run `aba approve` too.",
              f"2. Optionally write guidance for the coder under \"{GUIDANCE_HEADING}\" below (no need to commit it).",
              f"3. Run `aba unblock . {item_id}`, then `aba run .`. The item gets a fresh 3 rounds, and the coder",
              "   reads this file, guidance included.",
              f"", f"Round-by-round findings: `aba/rounds/{item_id}/`.", "",
              GUIDANCE_HEADING, "", "(Write here.)", "", render_run_summary(summary).rstrip()]
    return "\n".join(lines) + "\n"


def _what_is_needed(item_id: str, reason: str) -> str:
    if reason.startswith("needs human:"):
        return f"The coder stopped because it needs something only you can give: {reason.removeprefix('needs human:').strip()}"
    if reason == "round limit":
        return (f"{item_id} failed review or its checks in all 3 rounds. Read the findings above and in the round "
                "files, then fix the cause yourself, clarify the plan, or tell the coder what to do differently.")
    if reason.startswith("step failed"):
        return ("A step kept failing for a reason that isn't the code (a crashed or timed-out call, Docker, the "
                "workbench, or a scanner). Check Docker and the reason above, then unblock to retry.")
    return "Read the reason and the findings above."


def render_report(plan: "Plan", state: "RunState", final: "FinalCheckResult", decisions: str,
                  summary: RunSummary, repo_name: str, old_test_diffs: list[str] | None = None) -> str:
    outcome = ("Every acceptance scenario passes in the workbench, and the packaged app's image builds (the "
               "scenarios weren't run in it)." if plan.app_kind == "cli" else
               "Every acceptance scenario passes, in the workbench and in the packaged app.")
    lines = [f"# {repo_name}: built by ABA", "",
             f"{outcome} Run {state.run_id}.", "",
             *_render_feature(plan, state, summary), *_render_old_tests(old_test_diffs or []),
             "## How to run it", "",
             "In a terminal, in this folder (the app keeps running there until you press Ctrl+C):", "",
             "- Safer: `aba start .` checks `docker-compose.yml` first, then runs `docker compose up --build`.",
             "- Plain: `docker compose up --build`, if you'd rather skip the check."]
    if plan.app_kind == "cli":
        service = plan.package.service if plan.package else final.cli_service
        lines.append(f"- It's a command-line app: `docker compose run --rm {service or '<service>'} <arguments>`"
                     + ("." if service else ", with the service's name from `docker-compose.yml`."))
    elif final.app_url:
        lines.append(f"- Then open {final.app_url}.")
    else:
        lines.append(f"- `docker-compose.yml` publishes no host port for `{plan.package.service}`; add a `ports` "
                     "entry to reach it from your browser.")
    lines += ["", "## Scenario results", "",
              "| Scenario | Description | Item | Workbench | Packaged |", "|---|---|---|---|---|"]
    for scenario in plan.lasting_scenarios:
        packaged = final.packaged_scenarios.get(scenario.id) or ("build only" if plan.app_kind == "cli" else "-")
        lines.append(f"| {scenario.id} | {_cell(scenario.description)} | {plan.owner_of(scenario.id)} | "
                     f"{final.workbench_scenarios.get(scenario.id, '-')} | {packaged} |")
    lines += ["", "## Items", "", "| Item | Status | Rounds | Unblocked |", "|---|---|---|---|"]
    for item_id, item_state in state.items.items():
        lines.append(f"| {item_id} | {item_state.status} | {item_state.round} | {item_state.unblock_count} |")
    lines += ["", "## Decisions the agents made", "", decisions.strip() or "None recorded."]
    if final.notes:
        lines += ["", "## Scan notes (warnings, not failures)", "", *[f"- {note}" for note in final.notes]]
    lines += ["", render_run_summary(summary).rstrip()]
    return "\n".join(lines) + "\n"


def _render_feature(plan: "Plan", state: "RunState", summary: RunSummary) -> list[str]:
    """What a run on a finished app added, changed, and removed; nothing for an app's first build."""
    if not state.feature_items:
        return []
    calls = sum(role.calls for role in summary.roles)
    cost = sum(role.total_cost_usd for role in summary.roles)
    lines = ["## Added in this build", "", f"{calls} agent calls, about ${cost:.2f}.", ""]
    for item_id in state.feature_items:
        item = plan.item(item_id)
        lines.append(f"- **{item.id} {_cell(item.title)}**")
        lines += [f"  - Changed {scenario_id}: {_cell(plan.scenario(scenario_id).description)}. Now: "
                  f"{_cell(plan.scenario(scenario_id).expected)}" for scenario_id in item.changes]
        lines += [f"  - Removed {scenario_id}: {_cell(plan.scenario(scenario_id).description)}" for scenario_id in item.removes]
    return [*lines, ""]


def _render_old_tests(diffs: list[str]) -> list[str]:
    if not diffs:
        return []
    return ["## Earlier tests that were updated", "",
            "A later item made these outdated, so QA updated them and a separate reviewer agreed. Worth a look, because "
            "a test that checks less than before can hide a problem:", "", *[f"- `{path}`" for path in diffs], ""]


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")[:300]


# --- build status ---
# `aba status`: where a build stands, from what ABA records (the approval, `aba/state.json`, the run
# lock), in plain words with the next thing to do.


class BuildStatus(StrEnum):
    RUNNING = "running"
    NOT_APPROVED = "not approved"
    CHANGED_SINCE_APPROVAL = "changed since approval"
    NOT_STARTED = "not started"
    PLAN_DROPPED_ITEMS = "plan dropped items"
    BLOCKED = "blocked"
    CUT_OFF = "cut off"
    DONE = "done"
    STOPPED = "stopped"


class RunStateUnreadable(RuntimeError):
    """Raised when `aba/state.json` can't be read as ABA's run state."""


def describe_build_status(repo_root: Path, is_running: bool, shown_repo: str = ".") -> tuple[BuildStatus, str]:
    """The build's status, and text for the user. The first line is always `status: <status>` (for
    skills to read); then a headline with the next step, one line per item, and the report files.
    `shown_repo` is the repo as the user named it, for the commands in the text."""
    status, headline, item_lines = _build_status(repo_root, is_running, shown_repo)
    present = [name.as_posix() for name in (_REPORT_FILE, _BLOCKED_FILE) if (repo_root / name).is_file()]
    files = [f"Files: {', '.join(present)}"] if present else []
    return status, "\n".join([f"status: {status}", headline, *item_lines, *files])


_REPORT_FILE = Path("aba/REPORT.md")
_BLOCKED_FILE = Path("aba/BLOCKED.md")


def _build_status(repo_root: Path, is_running: bool, repo: str) -> tuple[BuildStatus, str, list[str]]:
    if is_running:
        return BuildStatus.RUNNING, "A build is running now. `git log --oneline` shows its steps.", []
    plan = load_plan(repo_root)
    if plan.approved is None:
        return BuildStatus.NOT_APPROVED, f"The plan isn't approved yet: `aba approve {repo} --commit`.", []
    if plan.approved.plan_hash != compute_plan_hash(repo_root):
        return (BuildStatus.CHANGED_SINCE_APPROVAL,
                f"The plan changed since {plan.approved.by} approved it; approve it again: `aba approve {repo} --commit`.",
                [])
    try:
        state = load_run_state(repo_root)
    except ValueError as error:  # pydantic's ValidationError, or JSON that doesn't parse
        raise RunStateUnreadable(f"aba/state.json can't be read: {str(error).splitlines()[0]}") from error
    if state is None:
        return BuildStatus.NOT_STARTED, f"Approved, not started yet: `aba run {repo}`.", []

    plan_ids = [item.id for item in plan.items] + [FINAL_ITEM_ID]
    lines = [f"  {item_id:10} {item.status}" + (f": {item.blocked_reason}" if item.blocked_reason else "")
             for item_id, item in state.items.items()]
    added = [item_id for item_id in plan_ids if item_id not in state.items]
    lines += [f"  {item_id:10} pending (added to the plan)" for item_id in added]
    dropped = sorted(set(state.items) - set(plan_ids))
    if dropped:
        return (BuildStatus.PLAN_DROPPED_ITEMS,
                f"The approved plan no longer has {', '.join(dropped)}, which the build already worked on; "
                f"`aba run` refuses until they're back in the plan.", lines)
    blocked = [item_id for item_id, item in state.items.items() if item.status is ItemStatus.BLOCKED]
    if blocked:
        return (BuildStatus.BLOCKED, f"Blocked on {blocked[0]}. Read aba/BLOCKED.md, then "
                f"`aba unblock {repo} {blocked[0]}` and `aba run {repo}`.", lines)
    if state.in_progress is not None:
        step = state.in_progress
        return (BuildStatus.CUT_OFF, f"Stopped partway through {step.item_id} round {step.round} ({step.role}); "
                f"`aba run {repo}` resumes it.", lines)
    if added:
        return (BuildStatus.STOPPED, f"The plan gained items since the build last ran; `aba run {repo}` builds them"
                " (and runs the final pass again).", lines)
    if state.items[FINAL_ITEM_ID].status is ItemStatus.DONE:
        return (BuildStatus.DONE, f"Done: every scenario passes. Read aba/REPORT.md, then `aba start {repo}`.", lines)
    return (BuildStatus.STOPPED, "Stopped between steps (usage limit, Docker, or a closed session); "
            f"`aba run {repo}` continues it.", lines)
