"""The orchestrator's loop: one approved plan through code → review → QA until done or blocked.

Each step runs the reliability loop: context builder → LLM → policy gate → runtime → verify →
accepted result (commit), with observability recording every call and findings fed back."""

import time
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from aba.context_builder import PromptContext, build_instructions_file, build_role_prompt
from aba.llm import (
    AgentInvocation,
    CliClaudeRunner,
    ClaudeOutputUnreadable,
    ClaudeResult,
    ClaudeRunner,
    ClaudeTimeout,
)
from aba.observability import CallLog, record_for_failed_call, record_from_result
from aba.plan import (
    Plan,
    PlanChangedSinceApproval,
    PlanInvalid,
    compute_plan_hash,
    require_approved_plan,
)
from aba.policy_gate import (
    ACCEPTANCE_TEST_DIRECTORY,
    Role,
    TOOLS_BY_ROLE,
    build_permission_settings,
    write_permission_settings,
)
from aba.repository import ControlDirectory, HardenedGit, RunLock, default_control_root, run_lock_path
from aba.run_state import (
    ItemState,
    ItemStatus,
    NextStep,
    Outcome,
    QaStatus,
    ReviewVerdict,
    RunBlocked,
    RunState,
    STATE_FILE,
    StatusLineUnreadable,
    StepMarker,
    apply_outcome,
    extract_decisions,
    first_line,
    new_run_state,
    next_step,
    parse_coder_status,
    parse_qa_status,
    parse_review_verdict,
    save_run_state,
    start_item,
)
from aba.runtime import CliDockerClient, DockerClient, Workbench, WorkbenchSession, WorkbenchUnavailable, load_or_create_credentials
from aba.verify import (
    GateResult,
    IntegrityGuard,
    IntegrityViolation,
    UntrustedRepository,
    check_denials,
    check_step_changes,
    find_dangerous_git_settings,
    run_acceptance_gate,
    run_unit_test_gate,
)


ROLE_TIMEOUT_SECONDS: dict[Role, int] = {Role.CODER: 1800, Role.REVIEWER: 900, Role.QA: 1800}
ROUNDS_DIRECTORY = Path("aba/rounds")
RUNS_DIRECTORY = Path("aba/runs")
DECISIONS_FILE = Path("aba/decisions.md")
DRIVER_OWNED_DIRECTORY = "aba"


class RunOutcome(StrEnum):
    """How a call to `Driver.run` ended."""

    ALL_ITEMS_DONE = "all_items_done"
    BLOCKED = "blocked"
    USAGE_LIMIT = "usage_limit"


class DirtyWorkingTree(RuntimeError):
    """Raised when the repo has uncommitted changes the driver didn't make; it never discards them."""


class _UsageLimitReached(Exception):
    pass


class Driver:
    """Runs an approved plan. Safe to call again after any stop: it resumes from the repo's state."""

    def __init__(
        self,
        repo_root: Path,
        control: ControlDirectory,
        runner: ClaudeRunner,
        workbench: Workbench,
        clock: Callable[[], datetime],
        user_claude_md: Path,
        secrets: tuple[str, ...] = (),
    ):
        """`secrets` are values (e.g. service passwords) that must never be written into the repo."""
        self._repo = repo_root.resolve()
        self._secrets = tuple(secret for secret in secrets if secret)
        self._control = control
        self._runner = runner
        self._workbench = workbench
        self._clock = clock
        self._user_claude_md = user_claude_md
        self._plan: Plan | None = None

    def run(self, lock_already_held: bool = False) -> RunOutcome:
        """Run the plan. `lock_already_held` is for a caller (run_plan) that took the repo's run
        lock before starting Docker, so a second run can't touch the first one's containers."""
        if self._control.repo_root != self._repo:
            raise ValueError(f"control directory belongs to {self._control.repo_root}, not {self._repo}")
        self._control.create()
        if lock_already_held:
            return self._run_locked()
        with RunLock(run_lock_path(self._repo)):
            return self._run_locked()

    # Setup

    def _run_locked(self) -> RunOutcome:
        self._guard = IntegrityGuard(self._repo, trusted_store=self._control.trusted_snapshot_path)
        self._refuse_untrusted_git_setup()
        self._git = HardenedGit(self._repo, self._control.empty_hooks_directory, self._guard)
        # Recover before loading the plan: a cut-off step may have left a changed plan behind.
        state = self._recover_committed_state()
        self._plan = require_approved_plan(self._repo)
        if state is None:
            state = new_run_state(self._plan, self._clock().strftime("%Y%m%d-%H%M%S"))
            state = self._save_and_commit(state, f"aba: start run {state.run_id}")
        else:
            state = self._reconcile_with_plan(state)
        self._log = CallLog(self._repo / RUNS_DIRECTORY / state.run_id)

        while True:
            try:
                step = next_step(state, self._plan)
            except RunBlocked:
                return RunOutcome.BLOCKED
            if step is None:
                return RunOutcome.ALL_ITEMS_DONE
            try:
                state = self._run_step(state, step)
            except _UsageLimitReached:
                return RunOutcome.USAGE_LIMIT

    def _refuse_untrusted_git_setup(self) -> None:
        """Git's own files must match what ABA last trusted, and pass the allowlist audit."""
        try:
            self._guard.verify_git_files_against_trusted_store()
        except IntegrityViolation as violation:
            raise UntrustedRepository(
                f"git's own files changed since ABA last ran ({', '.join(violation.changed)}). "
                f"Inspect them; if you made the change, delete {self._control.trusted_snapshot_path}"
            ) from violation
        findings = find_dangerous_git_settings(self._repo)
        if findings:
            raise UntrustedRepository("refusing to run git in this repo: " + "; ".join(findings))

    def _recover_committed_state(self) -> RunState | None:
        """The committed state is the truth: a step lands only when its commit does.

        A committed in-progress marker means the step was cut off; everything uncommitted is
        stashed (never deleted) and the step will run again. Otherwise the tree must be clean.
        """
        committed = self._git.file_at_head(STATE_FILE.as_posix())
        state = RunState.model_validate_json(committed) if committed else None
        if state is not None and state.in_progress is not None:
            marker = state.in_progress
            label = f"{marker.item_id} r{marker.round} {marker.role}"
            stashed = self._git.save_uncommitted_changes(f"aba: uncommitted changes when resuming cut-off {label}")
            self._git.discard_uncommitted_changes()
            self._guard.accept_current()
            note = " (uncommitted changes saved in git stash)" if stashed else ""
            state = state.model_copy(update={"in_progress": None})
            return self._save_and_commit(state, f"aba: discard cut-off {label}{note}")
        self._refuse_if_dirty()
        self._guard.accept_current()
        return state

    def _reconcile_with_plan(self, state: RunState) -> RunState:
        plan_ids = {item.id for item in self._plan.items}
        dropped = set(state.items) - plan_ids
        if dropped:
            raise PlanInvalid(f"the approved plan no longer has items that have run state: {sorted(dropped)}")
        added = {item_id: ItemState() for item_id in plan_ids - set(state.items)}
        return state.model_copy(update={"items": {**state.items, **added}}) if added else state

    def _refuse_if_dirty(self) -> None:
        if self._git.is_dirty():
            raise DirtyWorkingTree(
                f"{self._repo} has uncommitted changes; commit them before running ABA: "
                + ", ".join(self._git.changed_files()[:10])
            )

    # One step

    def _run_step(self, state: RunState, step: NextStep) -> RunState:
        if state.items[step.item_id].status is ItemStatus.PENDING:
            state = start_item(state, step.item_id, self._git.head())
        item_state = state.items[step.item_id]
        round_number = item_state.round
        role = step.role
        label = f"{step.item_id} r{round_number} {role}"

        invocation, review_diff_path = self._prepare_call(state, step, round_number)
        state = state.model_copy(
            update={"in_progress": StepMarker(item_id=step.item_id, round=round_number, role=role)}
        )
        state = self._save_and_commit(state, f"aba: begin {label}")

        started_at = self._clock()
        started = time.monotonic()
        try:
            # A dead workbench would waste a whole agent call; restart it once or fail the step.
            self._workbench.ensure_running()
            result, failure = self._call_agent(invocation)
        except WorkbenchUnavailable as error:
            result, failure = None, f"workbench unavailable: {error}"
        duration = time.monotonic() - started
        # Nothing the agent started may keep writing while its changes are checked.
        quiesce_failure = self._quiesce()
        if failure is None and quiesce_failure is not None and not (result is not None and result.is_usage_limit):
            failure = quiesce_failure

        if result is not None and result.is_usage_limit:
            self._discard_step_changes()
            self._record(state, step, round_number, started_at, duration, result, None, "usage_limit")
            state = state.model_copy(update={"in_progress": None})
            self._save_and_commit(state, f"aba: usage limit during {label}")
            raise _UsageLimitReached()

        removed_after_gate: list[str] = []
        agent_files: set[str] = set()
        if failure is None:
            failure, agent_files = self._check_step(role, step.item_id, result)
        if failure is not None:
            self._discard_step_changes()
            outcome, reason, gate = Outcome.STEP_FAILED, failure, None
        else:
            outcome, reason, gate = self._judge(state, step, result)
            if outcome is not Outcome.STEP_FAILED:
                outcome, reason, removed_after_gate = self._check_after_gate(agent_files, outcome, reason)

        self._write_findings(step, round_number, item_state.step_attempts, outcome, result, reason, gate, removed_after_gate)
        if result is None:
            self._log.append(record_for_failed_call(
                run_id=state.run_id, item_id=step.item_id, round=round_number, role=str(role),
                started_at=started_at, duration_seconds=round(duration, 3), error=self._redact(reason), outcome=str(outcome),
            ))
        else:
            self._record(state, step, round_number, started_at, duration, result, _safe_first_line(result), outcome)
            decisions = extract_decisions(result.final_text) if outcome is not Outcome.STEP_FAILED else None
            if decisions:
                self._append_decisions(label, decisions)

        state = apply_outcome(state, step.item_id, outcome, reason)
        state = state.model_copy(update={"in_progress": None})
        return self._save_and_commit(state, f"aba: {label} -> {outcome}")

    def _prepare_call(self, state: RunState, step: NextStep, round_number: int) -> tuple[AgentInvocation, str | None]:
        role = step.role
        review_diff_path = None
        existing_diff = ROUNDS_DIRECTORY / step.item_id / f"{round_number}-diff.patch"
        if role is Role.QA and (self._repo / existing_diff).is_file():
            review_diff_path = existing_diff.as_posix()
        if role is Role.REVIEWER:
            base = state.items[step.item_id].base_commit
            diff_path = ROUNDS_DIRECTORY / step.item_id / f"{round_number}-diff.patch"
            self._write_repo_file(diff_path, self._git.diff_since(base, excluded=(DRIVER_OWNED_DIRECTORY,)))
            review_diff_path = diff_path.as_posix()

        settings_path = write_permission_settings(
            build_permission_settings(self._repo, self._workbench.name, role),
            self._control.settings_path(role),
        )
        instructions_path = build_instructions_file(
            self._user_claude_md, self._repo, self._control.instructions_path
        )
        prompt = build_role_prompt(
            PromptContext(
                role=role,
                item=self._plan.item(step.item_id),
                round=round_number,
                scenarios=self._plan.scenarios_for(step.item_id),
                workbench_name=self._workbench.name,
                prior_findings=self._prior_findings(step.item_id, round_number, role),
                review_diff_path=review_diff_path,
                user_guidance=None,
            ),
            self._plan,
        )
        reference = self._control.archive_instructions(state.run_id, instructions_path.read_text(encoding="utf-8"))
        self._log.save_prompt(role, prompt, reference)
        invocation = AgentInvocation(
            prompt=prompt,
            working_directory=self._repo,
            settings_path=settings_path,
            tools=TOOLS_BY_ROLE[role],
            instructions_path=instructions_path,
            timeout_seconds=ROLE_TIMEOUT_SECONDS[role],
        )
        return invocation, review_diff_path

    def _call_agent(self, invocation: AgentInvocation) -> tuple[ClaudeResult | None, str | None]:
        try:
            result = self._runner.run(invocation)
        except (ClaudeTimeout, ClaudeOutputUnreadable) as error:
            return None, str(error)
        if result.is_error and not result.is_usage_limit:
            return result, f"agent call failed: {result.final_text[:500]}"
        return result, None

    def _check_step(self, role: Role, item_id: str, result: ClaudeResult) -> tuple[str | None, set[str]]:
        """Policy and integrity checks on what the step changed.

        Returns (failure reason or None, the files the agent changed).
        """
        allowed = frozenset({ACCEPTANCE_TEST_DIRECTORY}) if role is Role.QA else frozenset()
        changed = self._guard.changed()
        try:
            # Only allowed targets changed and git's own files are untouched, so git may run; the
            # baseline moves only once the step's changes are known to be its role's to make, so a
            # discard can still be checked against the pre-step baseline.
            self._guard.verify(allowed)
            changed_files = self._git.changed_files(allowed=allowed)
            check_step_changes(role, item_id, changed, changed_files)
            leaking = self._files_containing_secrets(changed_files)
            if leaking:
                return f"wrote a service password into {', '.join(leaking)}; read it from the environment instead", set()
        except IntegrityViolation as violation:
            return f"changed what the {role} may not: {', '.join(violation.changed)}", set()
        self._guard.accept_current()
        denied = [denial.get("tool_name", "?") for denial in result.raw.get("permission_denials") or []]
        denials = check_denials(denied)
        if not denials.passed:
            return f"{denials.summary}; {denials.details}", set()
        return None, set(changed_files)

    def _check_after_gate(self, agent_files: set[str], outcome: Outcome, reason: str) -> tuple[Outcome, str, list[str]]:
        """Gates run code the agents wrote. Before the driver writes anything, protected paths must
        be exactly as accepted, and files the test run created are put back rather than committed."""
        try:
            self._guard.verify()
        except IntegrityViolation as violation:
            self._discard_step_changes()
            return Outcome.STEP_FAILED, f"the test run changed protected paths: {', '.join(violation.changed)}", []
        written_by_gate = sorted(set(self._git.changed_files()) - agent_files)
        self._git.restore_paths(written_by_gate)
        return outcome, reason, written_by_gate

    def _discard_step_changes(self) -> None:
        """Put the tree back to the step's starting commit; protected paths must then match the
        pre-step baseline, or something (e.g. an ignored file) survived and the run stops."""
        self._git.discard_uncommitted_changes()
        self._guard.verify()

    def _quiesce(self) -> str | None:
        try:
            self._workbench.quiesce()
        except WorkbenchUnavailable as error:
            return f"workbench unavailable: {error}"
        return None

    def _judge(self, state: RunState, step: NextStep, result: ClaudeResult) -> tuple[Outcome, str, GateResult | None]:
        try:
            if step.role is Role.CODER:
                status = parse_coder_status(result.final_text)
                if not status.is_ready:
                    return Outcome.NEEDS_HUMAN, status.needs_human_reason or "", None
                self._workbench.quiesce()
                gate = run_unit_test_gate(self._workbench, self._plan)
                return (Outcome.CODER_READY if gate.passed else Outcome.UNIT_GATE_FAILED), gate.summary, gate
            if step.role is Role.REVIEWER:
                verdict = parse_review_verdict(result.final_text)
                passed = verdict is ReviewVerdict.SHIP
                return (Outcome.REVIEW_PASSED if passed else Outcome.REVIEW_FAILED), verdict.value, None
            qa_status = parse_qa_status(result.final_text)
            self._workbench.quiesce()
            gate = run_acceptance_gate(self._workbench, self._plan, self._scenarios_to_check(state, step.item_id))
            passed = gate.passed and qa_status is QaStatus.PASS
            return (Outcome.QA_PASSED if passed else Outcome.QA_FAILED), gate.summary, gate
        except StatusLineUnreadable as error:
            self._discard_step_changes()
            return Outcome.STEP_FAILED, str(error), None
        except WorkbenchUnavailable as error:
            self._discard_step_changes()
            return Outcome.STEP_FAILED, f"workbench unavailable: {error}", None

    def _scenarios_to_check(self, state: RunState, item_id: str) -> tuple[str, ...]:
        """The item's scenarios plus every finished item's, so regressions fail this item."""
        done_items = [done_id for done_id, done_state in state.items.items() if done_state.status is ItemStatus.DONE]
        scenario_ids = [scenario.id for scenario in self._plan.scenarios_for(item_id)]
        for done_item in done_items:
            scenario_ids += [scenario.id for scenario in self._plan.scenarios_for(done_item)]
        return tuple(scenario_ids)

    # Findings, decisions, records

    def _prior_findings(self, item_id: str, round_number: int, role: Role) -> str:
        directory = self._repo / ROUNDS_DIRECTORY / item_id
        if not directory.is_dir():
            return ""
        wanted = [f"{round_number - 1}-{earlier_role}.md" for earlier_role in (Role.CODER, Role.REVIEWER, Role.QA)]
        failed_prefix = f"{round_number}-{role}-failed-"
        paths = [directory / name for name in wanted if (directory / name).is_file()]
        paths += sorted(directory.glob(f"{failed_prefix}*.md"))
        return "\n\n".join(f"### {path.name}\n\n{path.read_text(encoding='utf-8').strip()}" for path in paths)

    def _write_findings(
        self, step: NextStep, round_number: int, attempts: int, outcome: Outcome,
        result: ClaudeResult | None, reason: str, gate: GateResult | None, removed_after_gate: list[str],
    ) -> None:
        name = f"{round_number}-{step.role}.md"
        if outcome is Outcome.STEP_FAILED:
            name = f"{round_number}-{step.role}-failed-{attempts + 1}.md"
        parts = [f"# {step.item_id} round {round_number}: {step.role} -> {outcome}", ""]
        if reason:
            parts += [f"Reason: {reason}", ""]
        if gate is not None:
            parts += ["## Verification gate", "", gate.summary, "", gate.details, ""]
        if removed_after_gate:
            parts += ["Files written during the test run were removed: " + ", ".join(removed_after_gate), ""]
        if result is not None:
            parts += ["## Agent's final message", "", result.final_text]
        self._write_repo_file(ROUNDS_DIRECTORY / step.item_id / name, "\n".join(parts).rstrip() + "\n")

    def _append_decisions(self, label: str, decisions: str) -> None:
        path = self._repo / DECISIONS_FILE
        existing = path.read_text(encoding="utf-8") if path.exists() else "# Decisions made during the run\n"
        self._write_repo_file(DECISIONS_FILE, f"{existing.rstrip()}\n\n## {label}\n\n{decisions}\n")

    def _record(
        self, state: RunState, step: NextStep, round_number: int, started_at: datetime, duration: float,
        result: ClaudeResult, status_line: str | None, outcome: Outcome | str,
    ) -> None:
        self._log.append(
            record_from_result(
                run_id=state.run_id, item_id=step.item_id, round=round_number, role=str(step.role),
                started_at=started_at, duration_seconds=round(duration, 3), result=result,
                status_line=status_line, outcome=str(outcome),
            )
        )

    # Persistence

    def _write_repo_file(self, relative_path: Path, text: str) -> None:
        path = self._repo / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self._redact(text), encoding="utf-8")

    def _redact(self, text: str) -> str:
        """Test output often echoes connection strings; committed files must not carry passwords."""
        for secret in self._secrets:
            text = text.replace(secret, "[redacted]")
        return text

    def _files_containing_secrets(self, changed_files: list[str]) -> list[str]:
        found = []
        for relative_path in changed_files:
            path = self._repo / relative_path
            if not path.is_file() or path.is_symlink() or path.stat().st_size > 2_000_000:
                continue
            content = path.read_bytes()
            if any(secret.encode() in content for secret in self._secrets):
                found.append(relative_path)
        return found

    def _save_and_commit(self, state: RunState, message: str) -> RunState:
        """Persist state with the driver's own files, re-baseline integrity, and commit.

        Only the driver writes under aba/ (agents are blocked there), so that is the one change
        accepted here; anything else, e.g. test code run by a gate rewriting CLAUDE.md, stops the run.
        """
        save_run_state(self._repo, state)
        self._guard.verify(allowed=frozenset({DRIVER_OWNED_DIRECTORY}))
        if self._plan is not None and compute_plan_hash(self._repo) != self._plan.approved.plan_hash:
            raise PlanChangedSinceApproval("the plan changed during the run; refusing to commit")
        self._guard.accept_current()
        self._git.commit_all(message)
        return state


def _safe_first_line(result: ClaudeResult | None) -> str | None:
    if result is None:
        return None
    try:
        return first_line(result.final_text)
    except StatusLineUnreadable:
        return None


# --- composition root ---


def run_plan(
    repo_root: Path,
    docker: DockerClient | None = None,
    runner: ClaudeRunner | None = None,
    clock: Callable[[], datetime] = datetime.now,
    user_claude_md: Path | None = None,
) -> RunOutcome:
    """Run an approved plan for real: the one entry point that wires every stage together.

    The plan is checked before Docker is touched, so an unapproved plan fails in a second.
    """
    repo = repo_root.resolve()
    plan = require_approved_plan(repo)
    control = ControlDirectory(default_control_root(repo), repo).create()
    # The lock comes before any Docker call: a second run must not replace the first's containers.
    with RunLock(run_lock_path(repo)):
        credentials = load_or_create_credentials(control.services_env_path, repo)
        with WorkbenchSession(docker or CliDockerClient(), plan, repo, control) as workbench:
            driver = Driver(
                repo, control, runner or CliClaudeRunner(), workbench, clock,
                user_claude_md or Path.home() / ".claude" / "CLAUDE.md",
                secrets=tuple(credentials.values()),
            )
            return driver.run(lock_already_held=True)
