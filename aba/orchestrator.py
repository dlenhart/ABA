"""The orchestrator's loop: one approved plan through code → review → QA until done or blocked.

Each step runs the reliability loop: context builder → LLM → policy gate → runtime → verify →
accepted result (commit), with observability recording every call and findings fed back."""

import sys
import time
from collections.abc import Callable, Iterable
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
from aba.observability import (
    CallLog,
    read_round_records,
    record_for_failed_call,
    record_from_result,
    render_blocked,
    render_report,
    summarize,
)
from aba.plan import (
    FINAL_ITEM_ID,
    Item,
    Plan,
    Scenario,
    final_item,
    PlanChangedSinceApproval,
    PlanInvalid,
    compute_plan_hash,
    find_undeclared_changes,
    require_approved_plan,
)
from aba.policy_gate import (
    ACCEPTANCE_TEST_DIRECTORY,
    Role,
    TOOLS_BY_ROLE,
    build_permission_settings,
    write_permission_settings,
)
from aba.repository import (
    ControlDirectory,
    RunLock,
    default_control_root,
    load_built_work,
    open_trusted_repository,
    run_lock_path,
)
from aba.run_state import (
    MAX_STEP_ATTEMPTS,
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
    apply_final_check,
    apply_outcome,
    unblock_item,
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
from aba.runtime import (
    CliDockerClient,
    DockerClient,
    DockerUnavailable,
    Workbench,
    WorkbenchSession,
    WorkbenchUnavailable,
    load_or_create_credentials,
    prepare_protected_directories,
    remove_leftover_workbench,
)
from aba.runtime import ComposeStack, final_project_name
from aba.verify import (
    FinalCheck,
    FinalCheckError,
    FinalCheckResult,
    GateResult,
    IntegrityViolation,
    check_denials,
    check_no_test_disappeared,
    check_step_changes,
    read_acceptance_test_names,
    run_acceptance_gate,
    run_baseline_check,
    run_final_check,
    run_unit_test_gate,
)


ROLE_TIMEOUT_SECONDS: dict[Role, int] = {Role.CODER: 1800, Role.REVIEWER: 900, Role.QA: 1800}
ROUNDS_DIRECTORY = Path("aba/rounds")
RUNS_DIRECTORY = Path("aba/runs")
DECISIONS_FILE = Path("aba/decisions.md")
BLOCKED_FILE = Path("aba/BLOCKED.md")
REPORT_FILE = Path("aba/REPORT.md")
DRIVER_OWNED_DIRECTORY = "aba"
OLD_TESTS_DIFF_SUFFIX = "old-tests.patch"


class RunOutcome(StrEnum):
    """How a call to `Driver.run` ended."""

    ALL_ITEMS_DONE = "all_items_done"
    BLOCKED = "blocked"
    USAGE_LIMIT = "usage_limit"
    DOCKER_UNAVAILABLE = "docker_unavailable"


class DirtyWorkingTree(RuntimeError):
    """Raised when the repo has uncommitted changes the driver didn't make; it never discards them."""


class UnblockRefused(RuntimeError):
    """Raised when `aba unblock` can't apply: no run, no such item, or the item isn't blocked."""


class _UsageLimitReached(Exception):
    pass


class Driver:
    """Runs an approved plan. Safe to call again after any stop: it resumes from the repo's state."""

    def __init__(
        self,
        repo_root: Path,
        control: ControlDirectory,
        runner: ClaudeRunner,
        clock: Callable[[], datetime],
        user_claude_md: Path,
        secrets: tuple[str, ...] = (),
        final_check: FinalCheck | None = None,
        stop_leftover_workbench: Callable[[], None] = lambda: None,
    ):
        """`secrets` are values (e.g. service passwords) that must never be written into the repo.
        `final_check` is the final pass's check (a Strategy, so tests can script it).
        `stop_leftover_workbench` is called before recovering a cut-off step."""
        self._repo = repo_root.resolve()
        if control.repo_root != self._repo:
            raise ValueError(f"control directory belongs to {control.repo_root}, not {self._repo}")
        self._secrets = tuple(secret for secret in secrets if secret)
        self._control = control
        self._runner = runner
        self._clock = clock
        self._user_claude_md = user_claude_md
        self._final_check = final_check
        self._stop_leftover_workbench = stop_leftover_workbench
        self._plan: Plan | None = None
        self._state: RunState | None = None

    @property
    def plan(self) -> Plan:
        if self._plan is None:
            raise RuntimeError("call prepare() first")
        return self._plan

    def prepare(self) -> RunOutcome | None:
        """Everything that needs no Docker, in a safe order; the caller holds the run lock.

        Checks git's trustworthiness, recovers a cut-off step (before the approval check: the step
        may have left a changed plan behind), checks approval, and creates or reconciles state.
        Returns an outcome when there is nothing to run (blocked or finished), else None.
        """
        repository = open_trusted_repository(self._repo, self._control)
        self._guard, self._git = repository.guard, repository.git
        state = self._recover_committed_state()
        self._plan = require_approved_plan(self._repo)
        if state is None:
            state = new_run_state(self._plan, self._clock().strftime("%Y%m%d-%H%M%S"))
            state = self._save_and_commit(state, f"aba: start run {state.run_id}")
        else:
            state = state.model_copy(update={"built": load_built_work(self._git, state)})
            undeclared = find_undeclared_changes(state.built, self._plan)
            if undeclared:
                raise PlanInvalid("; ".join(undeclared))
            state = self._reconcile_with_plan(state)
        self._state = state
        self._log = CallLog(self._repo / RUNS_DIRECTORY / state.run_id)
        try:
            step = next_step(state, self._plan)
        except RunBlocked:
            return RunOutcome.BLOCKED
        return RunOutcome.ALL_ITEMS_DONE if step is None else None

    def run(self, workbench: Workbench, lock_already_held: bool = False) -> RunOutcome:
        """Run the plan in `workbench`. Safe to call again after any stop: it resumes from the repo's
        state. `lock_already_held` is for a caller (run_plan) that took the repo's run lock and
        called `prepare` before starting Docker, so a second run can't touch its containers."""
        if lock_already_held:
            return self._run_locked(workbench)
        with RunLock(run_lock_path(self._repo)):
            return self._run_locked(workbench)

    # Setup

    def _run_locked(self, workbench: Workbench) -> RunOutcome:
        self._workbench = workbench
        if self._state is None:
            early = self.prepare()
            if early is not None:
                return early
        state = self._state

        while True:
            try:
                step = next_step(state, self._plan)
            except RunBlocked:
                return RunOutcome.BLOCKED
            if step is None:
                return RunOutcome.ALL_ITEMS_DONE
            try:
                if state.needs_baseline_check:
                    state = self._run_baseline_check(state, step.item_id)
                    continue
                state = self._run_final_check(state) if step.is_final_check else self._run_step(state, step)
            except _UsageLimitReached:
                return RunOutcome.USAGE_LIMIT
            except DockerUnavailable as error:
                # The step's in-progress marker stays committed: the next run resumes it as a
                # cut-off step, saving whatever it left in the tree.
                print(f"aba: Docker became unreachable: {error}", file=sys.stderr)
                return RunOutcome.DOCKER_UNAVAILABLE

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
            # A closed session can leave its workbench running, with folders mounted that git must
            # be able to delete here.
            self._stop_leftover_workbench()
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
        """Items added to the plan (and `final`, for state from before the final pass existed) start
        pending; items dropped from it can't be reconciled."""
        plan_ids = {item.id for item in self._plan.items} | {FINAL_ITEM_ID}
        dropped = set(state.items) - plan_ids
        if dropped:
            raise PlanInvalid(f"the approved plan no longer has items that have run state: {sorted(dropped)}")
        added = {item_id: ItemState() for item_id in plan_ids - set(state.items)}
        if not added:
            return state
        final = state.items.get(FINAL_ITEM_ID)
        if final is not None and final.status is ItemStatus.DONE and set(added) - {FINAL_ITEM_ID}:
            # New work since the final pass: it must run again over the whole app.
            added[FINAL_ITEM_ID] = ItemState()
            return self._start_feature_build(state, added)
        if state.feature_items:  # added while a feature is still being built: part of the same build
            state = state.model_copy(update={"feature_items": (*state.feature_items, *self._in_plan_order(added))})
        return state.model_copy(update={"items": {**state.items, **added}})

    def _start_feature_build(self, state: RunState, added: dict[str, ItemState]) -> RunState:
        """New items on a finished app: a run of its own, so its calls, decisions, and report are about
        this work. The baseline check comes first."""
        started = state.model_copy(update={
            "run_id": self._clock().strftime("%Y%m%d-%H%M%S"),
            "items": {**state.items, **added},
            "feature_items": self._in_plan_order(added),
            "needs_baseline_check": True,
            "previous_run_id": state.run_id,
            "known_tests": (),
        })
        return self._save_and_commit(started, f"aba: start run {started.run_id}")

    def _in_plan_order(self, added: dict[str, ItemState]) -> tuple[str, ...]:
        return tuple(item.id for item in self._plan.items if item.id in added)

    def _archive_previous_run(self, run_id: str) -> None:
        """Move what the last run wrote, and this one would mix with, into that run's folder."""
        archive = self._repo / RUNS_DIRECTORY / run_id
        archive.mkdir(parents=True, exist_ok=True)
        for relative_path, archived_name in ((DECISIONS_FILE, "decisions.md"), (REPORT_FILE, "REPORT.md"),
                                             (ROUNDS_DIRECTORY / FINAL_ITEM_ID, "final-rounds")):
            if (self._repo / relative_path).exists():
                (self._repo / relative_path).rename(archive / archived_name)

    def _refuse_if_dirty(self) -> None:
        if self._git.is_dirty():
            raise DirtyWorkingTree(
                f"{self._repo} has uncommitted changes; commit them before running ABA: "
                + ", ".join(self._git.changed_files()[:10])
            )

    def _run_baseline_check(self, state: RunState, first_item_id: str) -> RunState:
        """Before work on a finished app: does it still pass its own tests? No agent is called. A failure
        doesn't stop the run; the first item's coder gets it as a finding and fixes it. Marked in progress
        like a step, so a crash partway is recovered like one."""
        marker = StepMarker(item_id=first_item_id, round=0, role=Role.QA)
        state = self._save_and_commit(state.model_copy(update={"in_progress": marker}), "aba: begin baseline check")
        removed = self._plan.removed_scenario_ids(set(_finished_items(state)))
        # A scenario this run changes is still met the old way, so only its test has to pass.
        scenario_ids = tuple(scenario_id for item_id in _finished_items(state)
                             for scenario_id in self._plan.item(item_id).acceptance if scenario_id not in removed)
        gates, known_tests = (), ()
        for attempt in range(1, MAX_STEP_ATTEMPTS + 1):
            try:
                self._workbench.ensure_running()
                gates, known_tests = run_baseline_check(self._workbench, self._plan, scenario_ids)
                break
            except (FinalCheckError, WorkbenchUnavailable) as error:
                # Says nothing about the app, so the coder isn't told it's broken; every item is still
                # checked against the earlier scenarios.
                print(f"aba: the baseline check could not run (attempt {attempt}): {error}", file=sys.stderr)
        self._check_after_gate(set(), Outcome.STEP_FAILED, "")
        if state.previous_run_id is not None:
            self._archive_previous_run(state.previous_run_id)
        failed = [gate for gate in gates if not gate.passed]
        if failed:
            parts = [f"# {first_item_id} round 0: baseline -> failed", "",
                     "Before this item started, the finished app already failed some of its own checks, probably because it "
                     "was edited after it was built. Fix this as part of the item, without undoing edits that don't "
                     "conflict with docs/product/spec.md.", ""]
            for gate in failed:
                parts += [gate.summary, "", "```", gate.details.strip(), "```", ""]
            self._write_repo_file(ROUNDS_DIRECTORY / first_item_id / "0-baseline.md", "\n".join(parts).rstrip() + "\n")
        state = state.model_copy(update={
            "needs_baseline_check": False, "known_tests": known_tests, "in_progress": None, "previous_run_id": None})
        outcome = "could not run" if not gates else "failed" if failed else "passed"
        return self._save_and_commit(state, f"aba: baseline check -> {outcome}")

    # One step

    def _run_step(self, state: RunState, step: NextStep) -> RunState:
        if state.items[step.item_id].status is ItemStatus.PENDING:
            state = start_item(state, step.item_id, self._git.head())
        item_state = state.items[step.item_id]
        round_number = item_state.round
        role = step.role
        label = f"{step.item_id} r{round_number} {step.name}"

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
            failure, agent_files = self._check_step(role, step.item_id, result, _finished_items(state))
        if failure is not None:
            self._discard_step_changes()
            outcome, reason, gate = Outcome.STEP_FAILED, failure, None
        else:
            outcome, reason, gate = self._judge(state, step, result)
            if outcome is not Outcome.STEP_FAILED:
                outcome, reason, removed_after_gate = self._check_after_gate(agent_files, outcome, reason)
            if outcome is Outcome.QA_PASSED and (
                self._old_tests_diff(state, step.item_id) or self._changed_scenarios_with_untouched_tests(state, step.item_id)
            ):
                outcome = Outcome.QA_PASSED_OLD_TESTS_CHANGED

        # After QA's last attempt the next reader is the coder, who looks for the round's plain file.
        is_qa_retry = outcome is Outcome.QA_TESTS_REJECTED and item_state.test_rejections + 1 < MAX_STEP_ATTEMPTS
        self._write_findings(step, round_number, is_qa_retry, outcome, result, reason, gate, removed_after_gate)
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

        state = apply_outcome(state, step.item_id, outcome, self._redact(reason))
        if step.item_id != FINAL_ITEM_ID and state.items[step.item_id].status is ItemStatus.DONE:
            state = state.model_copy(update={
                "known_tests": read_acceptance_test_names(self._workbench) or state.known_tests,
                "built": state.built.with_item(self._plan, step.item_id)})
        self._write_stop_reports(state, step.item_id, None)
        state = state.model_copy(update={"in_progress": None})
        return self._save_and_commit(state, f"aba: {label} -> {outcome}")

    def _prepare_call(self, state: RunState, step: NextStep, round_number: int) -> tuple[AgentInvocation, str | None]:
        role = step.role
        review_diff_path = None
        existing_diff = ROUNDS_DIRECTORY / step.item_id / f"{round_number}-diff.patch"
        if role is Role.QA and (self._repo / existing_diff).is_file():
            review_diff_path = existing_diff.as_posix()
        if step.is_test_review:
            diff_path = ROUNDS_DIRECTORY / step.item_id / f"{round_number}-{OLD_TESTS_DIFF_SUFFIX}"
            untouched = self._changed_scenarios_with_untouched_tests(state, step.item_id)
            note = (f"# The plan changes {', '.join(untouched)}, but QA left the tests in the owning items' folders as they "
                    "were.\n\n" if untouched else "")
            self._write_repo_file(diff_path, note + self._old_tests_diff(state, step.item_id))
            review_diff_path = diff_path.as_posix()
        elif role is Role.REVIEWER:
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
                item=self._item(step.item_id),
                round=round_number,
                scenarios=self._scenarios(step.item_id),
                workbench_name=self._workbench.name,
                prior_findings=self._prior_findings(step, round_number),
                review_diff_path=review_diff_path,
                user_guidance=self._guidance(state, step.item_id),
                is_test_review=step.is_test_review,
            ),
            self._plan,
        )
        reference = self._control.archive_instructions(state.run_id, instructions_path.read_text(encoding="utf-8"))
        self._log.save_prompt(step.name, prompt, reference)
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

    def _changed_scenarios_with_untouched_tests(self, state: RunState, item_id: str) -> tuple[str, ...]:
        """Scenarios the item changes whose owner's tests are as they were: the old test may pass without
        proving the new result."""
        base = state.items[item_id].base_commit
        return tuple(
            scenario_id for scenario_id in self._plan.item(item_id).changes
            if base and not self._git.diff_against(
                base, (f"{ACCEPTANCE_TEST_DIRECTORY}/{self._plan.owner_of(scenario_id)}",))
        )

    def _old_tests_diff(self, state: RunState, item_id: str) -> str:
        """What QA changed, since the item started, in the tests of items finished before it."""
        directories = tuple(f"{ACCEPTANCE_TEST_DIRECTORY}/{finished}" for finished in _finished_items(state))
        base = state.items[item_id].base_commit
        return self._git.diff_against(base, directories) if directories and base else ""

    def _check_step(self, role: Role, item_id: str, result: ClaudeResult,
                    finished_item_ids: tuple[str, ...]) -> tuple[str | None, set[str]]:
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
            check_step_changes(role, item_id, changed, changed_files, finished_item_ids)
            leaking = self._files_containing_secrets(changed_files)
            if leaking:
                return f"wrote a service password into {', '.join(leaking)}; read it from the environment instead", set()
        except IntegrityViolation as violation:
            return f"changed what the {role} may not: {', '.join(violation.changed)}", set()
        self._guard.accept_step_changes()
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
        self._guard.return_to_step_start()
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
            gate = self._check_old_tests(gate, state, step.item_id)
            if qa_status is QaStatus.PASS and gate.is_only_about_tests:
                return Outcome.QA_TESTS_REJECTED, gate.summary, gate
            passed = gate.passed and qa_status is QaStatus.PASS
            return (Outcome.QA_PASSED if passed else Outcome.QA_FAILED), gate.summary, gate
        except StatusLineUnreadable as error:
            self._discard_step_changes()
            return Outcome.STEP_FAILED, str(error), None
        except WorkbenchUnavailable as error:
            self._discard_step_changes()
            return Outcome.STEP_FAILED, f"workbench unavailable: {error}", None

    def _check_old_tests(self, gate: GateResult, state: RunState, item_id: str) -> GateResult:
        if not gate.passed:
            return gate
        if self._old_tests_diff(state, item_id):  # otherwise a missing name isn't QA's doing
            return check_no_test_disappeared(gate, state.known_tests, read_acceptance_test_names(self._workbench) or (),
                                             self._plan, self._plan.item(item_id))
        untouched = self._changed_scenarios_with_untouched_tests(state, item_id)
        if untouched and state.items[item_id].test_rejections == 0:
            # Asked once. If QA stands by the old tests, the test review decides.
            return GateResult(False, f"{gate.summary}, but the tests of changed scenarios are as they were",
                              f"This item changes {', '.join(untouched)}, but their tests weren't updated, so nothing shows the "
                              "new expected result. Update them where they are, or say exactly which existing check already "
                              "proves the new result.", gate.scenario_outcomes, is_only_about_tests=True)
        return gate

    def _guidance(self, state: RunState, item_id: str) -> str | None:
        """What the user wrote when unblocking the item (the archived BLOCKED.md), if anything."""
        guidance_path = state.items[item_id].guidance_path
        if guidance_path is None or not (self._repo / guidance_path).is_file():
            return None
        return (self._repo / guidance_path).read_text(encoding="utf-8")

    def _item(self, item_id: str) -> Item:
        return final_item(self._plan) if item_id == FINAL_ITEM_ID else self._plan.item(item_id)

    def _scenarios(self, item_id: str) -> tuple[Scenario, ...]:
        return self._plan.lasting_scenarios if item_id == FINAL_ITEM_ID else self._plan.scenarios_for(item_id)

    # The final pass

    def _run_final_check(self, state: RunState) -> RunState:
        """The driver's own check of the finished app; no agent is called. Like any step it is
        marked in progress first, so a crash re-runs it."""
        if self._final_check is None:
            raise RuntimeError("the driver has no final check configured")
        item_state = state.items[FINAL_ITEM_ID]
        round_number = item_state.round
        label = f"{FINAL_ITEM_ID} r{round_number} final-check"
        state = state.model_copy(
            update={"in_progress": StepMarker(item_id=FINAL_ITEM_ID, round=round_number, role=Role.QA)}
        )
        state = self._save_and_commit(state, f"aba: begin {label}")

        result, failure = None, None
        try:
            self._workbench.ensure_running()
            self._workbench.quiesce()
            result = self._final_check(self._workbench, self._plan)
        except (FinalCheckError, WorkbenchUnavailable) as error:
            failure = f"the final check could not run: {error}"
        quiesce_failure = self._quiesce()
        failure = failure or quiesce_failure

        if failure is None:
            outcome = Outcome.FINAL_CHECK_PASSED if result.passed else Outcome.FINAL_CHECK_FAILED
            outcome, failure_after, _ = self._check_after_gate(set(), outcome, "")
            if outcome is Outcome.STEP_FAILED:
                failure = failure_after
        if failure is not None:
            self._discard_step_changes()
            self._write_final_findings(round_number, Outcome.STEP_FAILED, failure, None, item_state.step_attempts)
            state = apply_outcome(state, FINAL_ITEM_ID, Outcome.STEP_FAILED, self._redact(failure))
            outcome = Outcome.STEP_FAILED
        else:
            head = self._git.head()  # before the driver writes under aba/, which git calls check
            self._write_final_findings(round_number, outcome, _failing_sections(result), result, item_state.step_attempts)
            state = apply_final_check(state, result.passed, head)
        self._write_stop_reports(state, FINAL_ITEM_ID, result)
        state = state.model_copy(update={"in_progress": None})
        return self._save_and_commit(state, f"aba: {label} -> {outcome}")

    def _write_stop_reports(self, state: RunState, item_id: str, final: FinalCheckResult | None) -> None:
        """BLOCKED.md when this step blocked its item, REPORT.md when the run is finished; written
        before the step's commit, so neither can be lost to a crash between them."""
        item_state = state.items[item_id]
        summary = summarize(self._log.records())
        if item_state.status is ItemStatus.BLOCKED:
            rounds = read_round_records(self._repo / ROUNDS_DIRECTORY / item_id)
            text = render_blocked(item_id, item_state.blocked_reason or "", rounds, summary, self._repo.name)
            self._write_repo_file(BLOCKED_FILE, text)
        elif item_id == FINAL_ITEM_ID and item_state.status is ItemStatus.DONE and final is not None:
            text = render_report(self._plan, state, final, self._decisions_for_report(), summary, self._repo.name,
                                 self._old_test_diff_paths(state))
            self._write_repo_file(REPORT_FILE, text)

    def _old_test_diff_paths(self, state: RunState) -> list[str]:
        """The diff of old tests that passed its test review, for each item of this run that updated any."""
        found = []
        for item_id in state.feature_items or tuple(item.id for item in self._plan.items):
            directory = self._repo / ROUNDS_DIRECTORY / item_id
            accepted = [record.round for record in read_round_records(directory)
                        if record.step == "test-review" and record.outcome == Outcome.REVIEW_PASSED]
            found += [(directory / f"{accepted[-1]}-{OLD_TESTS_DIFF_SUFFIX}").relative_to(self._repo).as_posix()] if accepted else []
        return found

    def _decisions_for_report(self) -> str:
        path = self._repo / DECISIONS_FILE
        if not path.is_file():
            return ""
        lines = path.read_text(encoding="utf-8").splitlines()[1:]  # drop the file's own title
        return "\n".join(f"#{line}" if line.startswith("## ") else line for line in lines).strip()

    def _write_final_findings(
        self, round_number: int, outcome: Outcome, reason: str, result: FinalCheckResult | None, attempts: int,
    ) -> None:
        name = f"{round_number}-final-check.md"
        if outcome is Outcome.STEP_FAILED:
            name = f"{round_number}-final-check-failed-{attempts + 1}.md"
        parts = [f"# {FINAL_ITEM_ID} round {round_number}: final-check -> {outcome}", ""]
        if reason:
            parts += [f"Reason: {reason}", ""]
        for section, gate in (result.sections if result else ()):
            parts += [f"## {section}: {'passed' if gate.passed else 'FAILED'}", "", gate.summary, ""]
            if gate.details and not gate.passed:
                parts += ["```", gate.details.strip(), "```", ""]
        if result and result.notes:
            parts += ["## Scan notes (not failing)", "", *[f"- {note}" for note in result.notes], ""]
        self._write_repo_file(ROUNDS_DIRECTORY / FINAL_ITEM_ID / name, "\n".join(parts).rstrip() + "\n")

    def _scenarios_to_check(self, state: RunState, item_id: str) -> tuple[str, ...]:
        """The item's scenarios plus every finished item's, so regressions fail this item."""
        item_ids = (item_id, *_finished_items(state))
        scenario_ids = [scenario.id for built_id in item_ids for scenario in self._plan.scenarios_for(built_id)]
        removed = self._plan.removed_scenario_ids(set(item_ids))
        return tuple(scenario_id for scenario_id in dict.fromkeys(scenario_ids) if scenario_id not in removed)

    # Findings, decisions, records

    def _prior_findings(self, step: NextStep, round_number: int) -> str:
        directory = self._repo / ROUNDS_DIRECTORY / step.item_id
        if not directory.is_dir():
            return ""
        wanted = [f"{round_number - 1}-{earlier_step}.md"
                  for earlier_step in ("baseline", "coder", "reviewer", "qa", "test-review", "final-check")]
        if step.is_test_review:
            wanted.append(f"{round_number}-qa.md")  # why QA changed the tests under review
            wanted += sorted(path.name for path in directory.glob(f"{round_number}-qa-failed-*.md"))
        failed_prefix = f"{round_number}-{step.name}-failed-"
        paths = [directory / name for name in wanted if (directory / name).is_file()]
        paths += sorted(directory.glob(f"{failed_prefix}*.md"))
        return "\n\n".join(f"### {path.name}\n\n{path.read_text(encoding='utf-8').strip()}" for path in paths)

    def _write_findings(
        self, step: NextStep, round_number: int, is_qa_retry: bool, outcome: Outcome,
        result: ClaudeResult | None, reason: str, gate: GateResult | None, removed_after_gate: list[str],
    ) -> None:
        name = f"{round_number}-{step.name}.md"
        if outcome is Outcome.STEP_FAILED or is_qa_retry:
            earlier = len(list((self._repo / ROUNDS_DIRECTORY / step.item_id).glob(f"{round_number}-{step.name}-failed-*.md")))
            name = f"{round_number}-{step.name}-failed-{earlier + 1}.md"
        parts = [f"# {step.item_id} round {round_number}: {step.name} -> {outcome}", ""]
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
                status_line=self._redact(status_line) if status_line else status_line, outcome=str(outcome),
            )
        )

    # Persistence

    def _write_repo_file(self, relative_path: Path, text: str) -> None:
        path = self._repo / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self._redact(text), encoding="utf-8")

    def keep_secrets(self, secrets: Iterable[str]) -> None:
        self._secrets = tuple({*self._secrets, *secrets})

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


def _finished_items(state: RunState) -> tuple[str, ...]:
    """Planned items that are done; `final` is ABA's own and has no tests."""
    return tuple(item_id for item_id, item in state.items.items()
                 if item.status is ItemStatus.DONE and item_id != FINAL_ITEM_ID)


def _failing_sections(result: FinalCheckResult) -> str:
    failing = [section for section, gate in result.sections if not gate.passed]
    return "failed: " + ", ".join(failing) if failing else ""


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

    The plan and run state are checked before Docker is touched, so an unapproved plan or a
    blocked run fails in a second.
    """
    repo = repo_root.resolve()
    control = ControlDirectory(default_control_root(repo), repo).create()
    # The lock comes before any Docker call: a second run must not replace the first's containers.
    docker = docker or CliDockerClient()
    stack = ComposeStack(docker, repo, final_project_name(repo), control.root / "compose-final.override.yml")
    with RunLock(run_lock_path(repo)):
        credentials = load_or_create_credentials(control.services_env_path, repo)
        driver = Driver(
            repo, control, runner or CliClaudeRunner(), clock,
            user_claude_md or Path.home() / ".claude" / "CLAUDE.md",
            secrets=tuple(credentials.values()),
            final_check=lambda workbench, plan: run_final_check(workbench, plan, stack),
            stop_leftover_workbench=lambda: remove_leftover_workbench(docker, repo),
        )
        # The workbench overlays these read-only; created before the driver's integrity baseline
        # so their appearance isn't mistaken for tampering.
        prepare_protected_directories(repo)
        # Recovery, approval, and a blocked or finished run are all settled before Docker starts.
        early = driver.prepare()
        if early is not None:
            return early
        # The approved plan is known only now, and its services may need passwords of their own.
        driver.keep_secrets(load_or_create_credentials(control.services_env_path, repo, driver.plan.services).values())
        with WorkbenchSession(docker, driver.plan, repo, control) as workbench:
            return driver.run(workbench, lock_already_held=True)


def unblock(repo_root: Path, item_id: str) -> RunState:
    """The user's go-ahead after a block (`aba unblock`): archive the item's rounds and BLOCKED.md,
    give the item a fresh 3 rounds, and commit, including the user's guidance in BLOCKED.md.

    Nothing else may be uncommitted: the user commits their own fixes, so ABA never sweeps up work
    it wasn't asked to."""
    repo = repo_root.resolve()
    control = ControlDirectory(default_control_root(repo), repo).create()
    with RunLock(run_lock_path(repo)):
        repository = open_trusted_repository(repo, control)
        git, guard = repository.git, repository.guard
        committed = git.file_at_head(STATE_FILE.as_posix())
        if committed is None:
            raise UnblockRefused(f"{repo} has no ABA run to unblock")
        state = RunState.model_validate_json(committed)
        if state.in_progress is not None:
            raise UnblockRefused("a step was cut off mid-run; run `aba run` to resume it first")
        if item_id not in state.items:
            raise UnblockRefused(f"there is no item {item_id!r} (items: {', '.join(state.items)})")
        if state.items[item_id].status is not ItemStatus.BLOCKED:
            raise UnblockRefused(f"item {item_id} is {state.items[item_id].status}, not blocked")
        others = [path for path in git.changed_files() if path != BLOCKED_FILE.as_posix()]
        if others:
            raise DirtyWorkingTree("commit your changes before unblocking (only aba/BLOCKED.md may be "
                                   "uncommitted): " + ", ".join(others[:10]))

        rounds = repo / ROUNDS_DIRECTORY / item_id
        archive = rounds / f"blocked-{state.items[item_id].unblock_count + 1}"
        archive.mkdir(parents=True, exist_ok=True)
        for path in sorted(rounds.iterdir()):
            if path.is_file():
                path.rename(archive / path.name)
        guidance_path = None
        if (repo / BLOCKED_FILE).is_file():
            (repo / BLOCKED_FILE).rename(archive / BLOCKED_FILE.name)
            guidance_path = (archive / BLOCKED_FILE.name).relative_to(repo).as_posix()
        state = unblock_item(state, item_id, guidance_path)
        save_run_state(repo, state)
        guard.verify(allowed=frozenset({DRIVER_OWNED_DIRECTORY}))
        guard.accept_current()
        git.commit_all(f"aba: unblock {item_id}")
        return state
