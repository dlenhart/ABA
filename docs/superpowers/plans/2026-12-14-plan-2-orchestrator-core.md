# ABA Plan 2: Orchestrator Core — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the driver that runs one approved plan through the code → review → QA loop, with its own verification gates, observability, crash-safe state, and hardened git, all proven with a fake Claude and a fake workbench.

**Architecture:** The orchestrator is a thin loop over pure parts: a validated plan model, a pure transition function (State pattern over item statuses), a context builder, the Plan 1 LLM adapter and policy gate, verification gates that run tests themselves through a `Workbench` port, an integrity guard that runs before every git command, and a call log. Every external system (Claude, Docker, clock) sits behind a port with a fake for tests (Ports and Adapters).

**Tech Stack:** Python 3.12, uv, pytest, pydantic 2, PyYAML, git CLI.

**Spec:** `docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md` — sections 2 (plan format), 3 (Git, CLAUDE.md in ABA runs), 4 (driver, verification gates, observability), 5 (roles), 6 (decisions), Vocabulary. Plan 1 findings: `docs/verification/2026-12-claude-headless-findings.md`.

Plan 2 of 5. Out of scope here: real workbench image, Docker adapter, backing services, real role prompt wording (Plan 3); final pass, output scans, `REPORT.md`/`BLOCKED.md` rendering, CLI, notifications (Plan 4); planning skill (Plan 5).

## Global Constraints

- User's rules override the skill: **implementation first, then tests** in each task; **no commit steps** (the user commits).
- Fail fast: invalid input raises a named exception; nothing is silently skipped or defaulted.
- `MAX_ROUNDS = 3` per item. `MAX_STEP_ATTEMPTS = 3` (one try + 2 retries) for step failures, which never consume rounds. `DENIAL_THRESHOLD = 3` permission denials in one step = step failure.
- Step timeouts: coder 1800 s, reviewer 900 s, QA 1800 s. Gate command timeout 900 s.
- Supported toolchains: `node`, `python`, `go`, `rust`, `dotnet`. Supported services: `postgres`, `redis`.
- Agents never run git. Every driver git call goes through `HardenedGit`, which verifies integrity first and passes `-c core.hooksPath=<empty ABA dir> -c core.fsmonitor=false`.
- Control files (settings, instructions, prompts sent, lock) live in a control directory **outside** the target repo; the driver refuses a control directory inside it.
- Reports from test runs go to `/aba-reports` in the workbench (a mount outside the repo, created in Plan 3); the driver deletes the report file before each gate run.
- Acceptance tests live in `tests/acceptance/<item id>/`; acceptance test names contain `[<scenario id>]`.
- Code goes in the stage packages: `aba/orchestrator/`, `aba/context_builder/`, `aba/verify/`, `aba/runtime/`, `aba/observability/` (spec Vocabulary).

## Review Focus

1. **Interrupted between the agent finishing and the driver committing** (power loss, Ctrl-C, usage limit): resume must neither lose the agent's round nor double-count it. Pinned in Task 9 (`test_resume_after_cut_off_step_reruns_it_once`).
2. **Plan YAML that parses but lies**: duplicate keys (PyYAML keeps the last one silently), dependency cycles, scenario owned by two items, id with `/` or `..` that would become a path. Pinned in Task 1.
3. **A test report that says nothing**: empty or malformed JUnit XML, all tests skipped, no test named for a scenario. Must fail the gate, never pass. Pinned in Task 5.
4. **A status line that isn't first, or appears twice** (an agent quoting the format in its own text). Pinned in Task 3.
5. **Two `aba run` processes on one repo** at once would corrupt state. Pinned in Task 8 (lock).

---

### Task 1: Plan model, loading, and approval hash

**Files:**
- Create: `aba/orchestrator/__init__.py`, `aba/orchestrator/plan_model.py`, `aba/orchestrator/plan_loader.py`
- Create: `schema/plan.schema.json` (exported from the model)
- Test: `tests/unit/orchestrator/test_plan_model.py`, `tests/unit/orchestrator/test_plan_loader.py`, `tests/fixtures/plans/valid/` (a small repo tree: `aba/plan.yaml`, `docs/product/spec.md`, `docs/architecture/overview.md`)

**Interfaces:**
- Produces:
  - pydantic models (all `model_config = ConfigDict(extra="forbid", frozen=True)`): `Approval(by: str, at: datetime, plan_hash: str)`, `Service(name: Literal["postgres","redis"], version: str)`, `RunCommands(install, build, start, stop, unit_tests, acceptance_tests: str)`, `Item(id, title, description: str, depends_on: tuple[str, ...], acceptance: tuple[str, ...])`, `Scenario(id, description: str, steps: tuple[str, ...], expected: str)`, `Plan(schema_version: Literal[1], approved: Approval | None, app_kind: Literal["web","cli","api"], toolchains: tuple[str, ...], services: tuple[Service, ...], run: RunCommands, items: tuple[Item, ...], scenarios: tuple[Scenario, ...])`
  - `SUPPORTED_TOOLCHAINS`, `IDENTIFIER_PATTERN = r"^[A-Za-z][A-Za-z0-9_-]{0,39}$"`, `RESERVED_ITEM_IDS = frozenset({"final"})`
  - `Plan.item(item_id) -> Item`, `Plan.scenarios_for(item_id) -> tuple[Scenario, ...]`, `Plan.items_in_dependency_order() -> tuple[Item, ...]` (topological; ties keep plan order)
  - `class PlanInvalid(ValueError)`, `class PlanNotApproved(RuntimeError)`, `class PlanChangedSinceApproval(RuntimeError)`
  - `PLAN_FILE = Path("aba/plan.yaml")`, `load_plan(repo_root: Path) -> Plan`, `compute_plan_hash(repo_root: Path) -> str`, `require_approved_plan(repo_root: Path) -> Plan`

- [ ] **Step 1: Implement `plan_model.py`.** Model validators enforce: ids match `IDENTIFIER_PATTERN`; item ids unique and not reserved; scenario ids unique; every `depends_on` names an item; no dependency cycles; every `acceptance` entry names a scenario; every scenario is owned by exactly one item; toolchains match `^(node|python|go|rust|dotnet)@[0-9][0-9.]*$`; no duplicate service names; every item has at least one acceptance scenario. Errors raise `PlanInvalid` with the offending id.
- [ ] **Step 2: Implement `plan_loader.py`.** YAML via a `SafeLoader` subclass that raises `PlanInvalid` on duplicate mapping keys. `compute_plan_hash`: SHA-256 over (a) canonical JSON (`sort_keys=True`, no whitespace) of the plan document **without** its `approved` key, then (b) for every file under `docs/architecture/` and `docs/product/` in sorted relative-path order, the relative path, a NUL, and the bytes. Returns `"sha256:<hex>"`. `require_approved_plan` raises `PlanNotApproved` when `approved` is missing and `PlanChangedSinceApproval` when `approved.plan_hash != compute_plan_hash(repo)`.
- [ ] **Step 3: Export the schema** with a small script `uv run python -m aba.orchestrator.plan_model` that writes `schema/plan.schema.json` from `Plan.model_json_schema()`.
- [ ] **Step 4: Write tests:**
  - `test_valid_fixture_loads` (counts of items/scenarios match the fixture)
  - `test_rejects_duplicate_yaml_keys` (Review Focus 2)
  - parametrized `test_rejects_invalid_plan`: unknown depends_on; cycle `I1→I2→I1`; scenario owned twice; scenario unowned; item with no acceptance; id `"../x"`; id `"a/b"`; item id `final`; toolchain `java@21`; toolchain `node`; service `mysql`; extra unknown key; `schema_version: 2`
  - `test_dependency_order_is_topological_and_stable`
  - `test_hash_ignores_approved_block` and `test_hash_changes_when_spec_doc_changes` and `test_hash_changes_when_doc_added`
  - `test_require_approved_rejects_missing_approval`, `test_require_approved_rejects_changed_plan`, `test_require_approved_accepts_matching_hash`
  - `test_schema_file_is_current` (regenerating equals the committed file)
- [ ] **Step 5: Verify:** `uv run pytest tests/unit/orchestrator -v` → pass.

---

### Task 2: Run state and transitions

Pure: no I/O except `load_run_state`/`save_run_state`.

**Files:**
- Create: `aba/orchestrator/run_state.py`, `aba/orchestrator/transitions.py`
- Test: `tests/unit/orchestrator/test_run_state.py`, `tests/unit/orchestrator/test_transitions.py`

**Interfaces:**
- Consumes: `Plan`, `Role` (Plan 1).
- Produces:
  - `class ItemStatus(StrEnum)`: `PENDING, CODING, REVIEW, QA, DONE, BLOCKED`
  - `ItemState(status: ItemStatus, round: int, step_attempts: int, base_commit: str | None, blocked_reason: str | None)` (pydantic, mutable copies via `model_copy`)
  - `StepMarker(item_id: str, round: int, role: Role)` — set while a step is running
  - `RunState(schema_version: Literal[1], run_id: str, items: dict[str, ItemState], in_progress: StepMarker | None)`
  - `STATE_FILE = Path("aba/state.json")`, `new_run_state(plan: Plan, run_id: str) -> RunState`, `load_run_state(repo_root) -> RunState | None`, `save_run_state(repo_root, state) -> None` (write to temp file, then `os.replace`)
  - `class Outcome(StrEnum)`: `CODER_READY, UNIT_GATE_FAILED, NEEDS_HUMAN, REVIEW_PASSED, REVIEW_FAILED, QA_PASSED, QA_FAILED, STEP_FAILED`
  - `@dataclass(frozen=True) NextStep(item_id: str, role: Role)`
  - `next_step(state: RunState, plan: Plan) -> NextStep | None` — `None` when every item is DONE; raises `RunBlocked(item_id, reason)` if any item is BLOCKED
  - `apply_outcome(state: RunState, item_id: str, outcome: Outcome, reason: str = "") -> RunState`
  - `class RunBlocked(RuntimeError)` with `item_id`, `reason`
  - `MAX_ROUNDS = 3`, `MAX_STEP_ATTEMPTS = 3`

- [ ] **Step 1: Implement.** Transition table (round starts at 1 when an item first enters CODING; `step_attempts` resets to 0 on every non-STEP_FAILED outcome):

  | From | Outcome | To |
  |---|---|---|
  | PENDING (chosen by `next_step`) | — | CODING, round 1 |
  | CODING | CODER_READY | REVIEW |
  | CODING | UNIT_GATE_FAILED, round < 3 | CODING, round + 1 |
  | CODING | UNIT_GATE_FAILED, round = 3 | BLOCKED ("round limit") |
  | CODING / REVIEW / QA | NEEDS_HUMAN | BLOCKED (reason) |
  | REVIEW | REVIEW_PASSED | QA |
  | QA | QA_PASSED | DONE |
  | REVIEW / QA | REVIEW_FAILED / QA_FAILED, round < 3 | CODING, round + 1 |
  | REVIEW / QA | REVIEW_FAILED / QA_FAILED, round = 3 | BLOCKED ("round limit") |
  | any active | STEP_FAILED, attempts + 1 < 3 | same status, attempts + 1 |
  | any active | STEP_FAILED, attempts + 1 = 3 | BLOCKED ("step failed 3 times: <reason>") |

  `next_step` returns the first item in dependency order that is not DONE, after confirming all its dependencies are DONE; role is CODER for PENDING/CODING, REVIEWER for REVIEW, QA for QA. Any other (status, outcome) pair raises `ValueError` (fail fast on driver bugs).
- [ ] **Step 2: Write tests** covering every table row, plus: `test_rounds_never_exceed_three`, `test_step_failures_do_not_consume_rounds`, `test_next_step_respects_dependencies`, `test_next_step_none_when_all_done`, `test_next_step_raises_when_blocked`, `test_invalid_transition_raises`, `test_state_round_trips_through_file`, `test_save_is_atomic` (no partial file if `os.replace` is never reached: simulate by raising inside the temp write, original file intact).
- [ ] **Step 3: Verify:** `uv run pytest tests/unit/orchestrator -v` → pass.

---

### Task 3: Status lines and decisions

**Files:**
- Create: `aba/orchestrator/status_lines.py`
- Test: `tests/unit/orchestrator/test_status_lines.py`

**Interfaces:**
- Produces:
  - `CoderStatus(is_ready: bool, needs_human_reason: str | None)`, `ReviewVerdict(StrEnum)`: `SHIP, SHIP_WITH_FIXES, DO_NOT_SHIP`; `QaStatus(StrEnum)`: `PASS, FAIL`
  - `parse_coder_status(text) -> CoderStatus`, `parse_review_verdict(text) -> ReviewVerdict`, `parse_qa_status(text) -> QaStatus`
  - `extract_decisions(text) -> str | None` — body of a `## Decisions` section, up to the next `## ` heading
  - `class StatusLineUnreadable(ValueError)`

- [ ] **Step 1: Implement.** The status line is the **first non-empty line**, exact grammar: `STATUS: READY` | `STATUS: NEEDS_HUMAN <reason, non-empty>` | `VERDICT: SHIP` | `VERDICT: SHIP WITH FIXES` | `VERDICT: DO NOT SHIP` | `QA: PASS` | `QA: FAIL`. Surrounding whitespace is stripped; nothing else is tolerated (no markdown bold, no lowercase).
- [ ] **Step 2: Write tests:** each valid form; `test_status_not_on_first_line_is_unreadable`; `test_later_quoted_status_is_ignored` (first line `VERDICT: DO NOT SHIP`, later line `VERDICT: SHIP` → DO_NOT_SHIP) (Review Focus 4); `test_bold_or_lowercase_is_unreadable`; `test_needs_human_without_reason_is_unreadable`; `test_extract_decisions_stops_at_next_heading`; `test_no_decisions_section_returns_none`.
- [ ] **Step 3: Verify:** `uv run pytest tests/unit/orchestrator/test_status_lines.py -v` → pass.

---

### Task 4: Hardened git and the integrity guard

**Files:**
- Create: `aba/verify/integrity_guard.py`, `aba/verify/git_config_audit.py`, `aba/verify/step_checks.py`, `aba/orchestrator/git_repository.py`
- Test: `tests/unit/verify/test_integrity_guard.py`, `tests/unit/verify/test_git_config_audit.py`, `tests/unit/verify/test_step_checks.py`, `tests/unit/orchestrator/test_git_repository.py`

**Interfaces:**
- Consumes: `take_snapshot`, `changed_paths`, `INTEGRITY_TARGETS` (Plan 1, `aba/verify/integrity.py`); `ACCEPTANCE_TEST_DIRECTORY` (Plan 1).
- Produces:
  - `class IntegrityViolation(RuntimeError)` with `changed: list[str]`
  - `IntegrityGuard(repo_root: Path)`: `verify(allowed: frozenset[str] = frozenset()) -> None` (raises if anything outside `allowed` changed since the baseline), `accept_current() -> None` (re-baseline)
  - `DANGEROUS_GIT_CONFIG_PREFIXES = ("filter.", "core.fsmonitor", "core.hookspath", "core.sshcommand", "core.pager", "core.editor", "sequence.editor", "diff.external", "gpg.program", "credential.helper", "include.", "includeif.")` plus suffix rules `merge.*.driver`, `diff.*.textconv`, `diff.*.command`
  - `find_dangerous_git_settings(repo_root: Path) -> list[str]` — reads `.git/config` with `git config --file <path> --list --null` (reading a file never runs code); also lists any non-`.sample` file in `.git/hooks/`
  - `class UntrustedRepository(RuntimeError)`
  - `check_step_changes(role: Role, item_id: str, changed: list[str], changed_files: list[str]) -> None` — raises `IntegrityViolation`: CODER may change no integrity target; QA may change only files under `tests/acceptance/<item_id>/`; REVIEWER may change nothing at all (`changed_files` must be empty)
  - `HardenedGit(repo_root: Path, empty_hooks_directory: Path, guard: IntegrityGuard)`: `head() -> str`, `is_dirty() -> bool` (porcelain incl. untracked), `changed_files() -> list[str]` (porcelain paths), `commit_all(message: str) -> str` (`add -A` then commit; returns new HEAD), `diff_since(commit: str) -> str`, `discard_uncommitted_changes() -> None` (`reset --hard HEAD` + `clean -fd`)

- [ ] **Step 1: Implement.** Every `HardenedGit` method calls `guard.verify()` before running git (so a tampered `.git/config` is caught before git reads it), and runs `git -C <repo> -c core.hooksPath=<empty dir> -c core.fsmonitor=false -c user.name=ABA -c user.email=aba@localhost …`. `empty_hooks_directory` must exist, be empty, and be outside the repo (else `ValueError`). Git failures raise `subprocess.CalledProcessError` with stderr included.
- [ ] **Step 2: Write tests** (real git in `tmp_path`):
  - guard: `test_verify_passes_when_unchanged`, `test_verify_raises_on_git_config_change`, `test_allowed_change_passes`, `test_accept_current_rebaselines`
  - audit: parametrized `test_flags_dangerous_setting` for `filter.x.clean`, `core.fsmonitor`, `diff.external`, `merge.x.driver`, `include.path`; `test_flags_non_sample_hook`; `test_clean_new_repo_has_no_findings`; `test_audit_does_not_execute_filters` (a filter command that would create a marker file; marker absent after audit)
  - step checks: coder touching `tests/acceptance` raises; QA writing `tests/acceptance/I1/x` for I1 passes; QA writing `tests/acceptance/I2/x` for I1 raises; QA touching `src/app.py` raises; reviewer with any changed file raises
  - git: `test_commit_all_returns_new_head`, `test_is_dirty_sees_untracked`, `test_discard_removes_untracked_but_keeps_ignored`, `test_git_refuses_after_config_tamper` (write `[filter "x"]` to config after construction → next call raises `IntegrityViolation`, and a marker the filter would create is absent), `test_hooks_do_not_run` (planted executable `pre-commit` that creates a marker; after `commit_all`, marker absent — set the planted hook up before taking the guard baseline), `test_repo_path_with_spaces_and_parentheses`
- [ ] **Step 3: Verify:** `uv run pytest tests/unit/verify tests/unit/orchestrator/test_git_repository.py -v` → pass.

---

### Task 5: Workbench port, test reports, and verification gates

**Files:**
- Create: `aba/runtime/workbench.py`, `aba/verify/junit_reports.py`, `aba/verify/gates.py`
- Create: `tests/fakes/__init__.py`, `tests/fakes/fake_workbench.py`
- Test: `tests/unit/verify/test_junit_reports.py`, `tests/unit/verify/test_gates.py`, `tests/unit/runtime/test_workbench.py`, `tests/fixtures/junit/` (pytest, vitest, go-junit-report, Playwright samples; empty suite; all skipped; malformed)

**Interfaces:**
- Produces:
  - `CommandResult(exit_code: int, output_tail: str, timed_out: bool)`; `class Workbench(Protocol)`: `name: str`; `execute(command: str, environment: dict[str, str], timeout_seconds: int) -> CommandResult`; `read_report(report_name: str) -> str | None`; `clear_report(report_name: str) -> None`
  - `REPORTS_MOUNT = "/aba-reports"`, `workbench_name_for(repo_root: Path) -> str` (`aba-<slug>-workbench`, slug = lowercase, non-alphanumerics → `-`, collapsed, trimmed, max 40 chars; must satisfy Plan 1's `WORKBENCH_NAME_PATTERN`)
  - `TestCase(name: str, outcome: Literal["passed","failed","skipped"])`, `TestReport(cases: tuple[TestCase, ...])` with `ran: int` (passed + failed), `failed: int`
  - `parse_junit(xml_text: str) -> TestReport`; `class ReportUnreadable(ValueError)`
  - `GateResult(passed: bool, summary: str, details: str)`
  - `UNIT_REPORT = "unit.xml"`, `ACCEPTANCE_REPORT = "acceptance.xml"`, `GATE_TIMEOUT_SECONDS = 900`, `DENIAL_THRESHOLD = 3`
  - `run_unit_test_gate(workbench: Workbench, plan: Plan) -> GateResult`
  - `run_acceptance_gate(workbench: Workbench, plan: Plan, scenario_ids: tuple[str, ...]) -> GateResult`
  - `check_denials(denied_tools: list[str]) -> GateResult`
  - `FakeWorkbench(name, scripted: list[tuple[CommandResult, str | None]])` — each `execute` pops the next (result, report XML to "write"); records commands and environments

- [ ] **Step 1: Implement.** `parse_junit` uses `xml.etree.ElementTree` on `<testsuites>` or `<testsuite>` roots; a `<testcase>` with `<failure>` or `<error>` is failed, with `<skipped>` is skipped. Malformed XML or no `<testcase>` raises `ReportUnreadable`. (Untrusted XML from the workbench: reject any document containing `<!DOCTYPE` before parsing.) Gates: clear the report, run the plan command with `{"ABA_REPORT_PATH": f"{REPORTS_MOUNT}/<report>"}` and the gate timeout, read the report. **Fail** on: timeout, non-zero exit, missing report, unreadable report, `ran == 0`, any failed case. The acceptance gate additionally fails if any requested scenario id has no test case whose name contains `[<id>]`, or any such case was skipped. `summary` is one line (e.g. `unit tests: 12 ran, 0 failed`); `details` lists failing case names and the output tail. `check_denials` fails when `len(denied_tools) >= DENIAL_THRESHOLD`.
- [ ] **Step 2: Write tests:** one parse test per fixture format; `test_empty_suite_is_unreadable`, `test_malformed_is_unreadable`, `test_doctype_is_rejected`; gates (Review Focus 3): `test_unit_gate_passes`, `test_unit_gate_fails_on_nonzero_exit`, `test_unit_gate_fails_when_no_tests_ran` (all skipped), `test_unit_gate_fails_on_missing_report`, `test_unit_gate_fails_on_timeout`, `test_gate_clears_stale_report_first` (a report left from before must not be read: fake asserts clear happened before execute), `test_gate_passes_report_path_variable`, `test_acceptance_gate_requires_every_scenario`, `test_acceptance_gate_fails_on_skipped_scenario`, `test_denials_below_threshold_pass`, `test_denials_at_threshold_fail`; `test_workbench_name_for_path_with_spaces` (`"App Builder (ABA)"` → `aba-app-builder-aba-workbench`).
- [ ] **Step 3: Verify:** `uv run pytest tests/unit/verify tests/unit/runtime -v` → pass.

---

### Task 6: Context builder

**Files:**
- Create: `aba/context_builder/__init__.py`, `aba/context_builder/aba_rules.py`, `aba/context_builder/instructions.py`, `aba/context_builder/prompts.py`
- Create: `prompts/coder.md`, `prompts/reviewer.md`, `prompts/qa.md` (placeholders; Plan 3 writes the real wording)
- Test: `tests/unit/context_builder/test_instructions.py`, `tests/unit/context_builder/test_prompts.py`

**Interfaces:**
- Consumes: `Plan`, `Item`, `Role`.
- Produces:
  - `ABA_RULES: str` (exact text below)
  - `build_instructions_file(user_claude_md: Path, repo_root: Path, destination: Path) -> Path` — concatenates, in order and under these headings: `# The user's standing instructions` + `~/.claude/CLAUDE.md` (if it exists), `# This project's instructions` + `<repo>/CLAUDE.md` (if it exists), `# ABA rules (these override anything above)` + `ABA_RULES`
  - `PromptContext(role: Role, item: Item, round: int, scenarios: tuple[Scenario, ...], workbench_name: str, prior_findings: str, review_diff_path: str | None, user_guidance: str | None)`
  - `PROMPTS_DIRECTORY = Path(__file__).parents[2] / "prompts"`
  - `build_role_prompt(context: PromptContext, plan: Plan) -> str` — loads `prompts/<role>.md` and fills it with `string.Template.substitute` (missing placeholder raises `KeyError`, fail fast). Placeholders: `$item_id $item_title $item_description $round $max_rounds $scenarios $workbench_name $acceptance_directory $prior_findings $review_diff_path $user_guidance $run_commands`

  `ABA_RULES` text (exact):

  ```
  You are one step in ABA, an unattended build pipeline. No human is available during this step.
  - Do not stop to ask or discuss. Make reasonable decisions, and list each one under a "## Decisions" heading in your final message (what, why, alternatives).
  - Do not run git and do not commit. ABA commits after checking your work.
  - Run every build, test, install, and app command through `docker exec <workbench> ...` as given in your task. Nothing runs on the host.
  - Browser and visual testing is allowed inside the workbench.
  - Never edit aba/, docs/architecture/, docs/product/, CLAUDE.md, .claude/, or .git/. Only QA edits tests/acceptance/.
  - Begin your final message with your status line, exactly as your task specifies, on the first line.
  ```

- [ ] **Step 1: Implement.** Placeholder prompt files contain every placeholder once and state their role and status-line grammar in one sentence each. `build_instructions_file` raises `ValueError` if `destination` is inside `repo_root`.
- [ ] **Step 2: Write tests:** `test_instructions_order_and_headings`, `test_missing_claude_md_files_are_skipped`, `test_aba_rules_come_last`, `test_destination_inside_repo_raises`; `test_prompt_fills_every_placeholder` (no `$` placeholder left), `test_missing_placeholder_raises`, `test_prompt_lists_item_scenarios_only`, `test_each_role_has_a_template`.
- [ ] **Step 3: Verify:** `uv run pytest tests/unit/context_builder -v` → pass.

---

### Task 7: Observability

**Files:**
- Create: `aba/observability/__init__.py`, `aba/observability/call_log.py`, `aba/observability/run_summary.py`
- Test: `tests/unit/observability/test_call_log.py`, `tests/unit/observability/test_run_summary.py`

**Interfaces:**
- Consumes: `ClaudeResult` (Plan 1).
- Produces:
  - `CallRecord` (pydantic): `run_id, item_id, round, role, started_at: datetime, duration_seconds: float, exit_code: int, is_error: bool, is_usage_limit: bool, turns: int | None, input_tokens: int | None, output_tokens: int | None, cost_usd: float | None, models: tuple[str, ...], denied_tools: tuple[str, ...], status_line: str | None, outcome: str`
  - `record_from_result(..., result: ClaudeResult, ...) -> CallRecord` — reads `num_turns`, `usage.input_tokens`, `usage.output_tokens`, `total_cost_usd`, `modelUsage` keys, `permission_denials[].tool_name`; missing fields become `None`, never guessed
  - `CallLog(run_directory: Path)`: `append(record) -> None` (one JSON line to `calls.jsonl`, flushed), `save_prompt(record_index: int, prompt: str, instructions: str) -> None` (to `prompts/<index>-<role>.md`), `records() -> list[CallRecord]`
  - `RunSummary`; `summarize(records) -> RunSummary` (per item: rounds used, final outcome; per role: calls, total seconds, total cost; total denials; usage-limit stops); `render_run_summary(summary) -> str` (Markdown tables)
  - Run directory: `aba/runs/<run id>/` in the target repo (committed with each step); prompts sent are saved there too.

- [ ] **Step 1: Implement.**
- [ ] **Step 2: Write tests:** `test_record_from_success_fixture` (uses Plan 1's `tests/fixtures/claude_output/success.json`; tokens and cost match the file), `test_record_from_error_fixture_has_none_for_missing_fields`, `test_append_then_records_round_trip`, `test_partial_last_line_is_reported` (a truncated final line raises `ValueError` naming the line, not silently dropped), `test_summary_counts_rounds_and_cost_per_role`, `test_render_contains_every_item`.
- [ ] **Step 3: Verify:** `uv run pytest tests/unit/observability -v` → pass.

---

### Task 8: Control directory, run lock, and LLM adapter hardening

**Files:**
- Create: `aba/orchestrator/control_directory.py`
- Modify: `aba/llm/runner.py`
- Test: `tests/unit/orchestrator/test_control_directory.py`, `tests/unit/llm/test_runner.py`

**Interfaces:**
- Produces:
  - `ControlDirectory(root: Path, repo_root: Path)` with paths `settings_path(role)`, `instructions_path`, `empty_hooks_directory`; `create()` raises `ValueError` if `root` is inside `repo_root` (resolved)
  - `default_control_root(repo_root) -> Path` = `~/.aba/control/<workbench slug>-<first 8 hex of sha256(resolved repo path)>`
  - `RunLock(control: ControlDirectory)`: context manager taking an exclusive non-blocking `fcntl.flock` on `<root>/run.lock`; raises `RunAlreadyActive` if held
  - `ClaudeResult` gains `stderr_tail: str` (last 2000 chars); `ClaudeOutputUnreadable` messages include it
  - `CliClaudeRunner.run` additionally raises `ValueError` if `settings_path` or `instructions_path` is inside `working_directory`

- [ ] **Step 1: Implement.**
- [ ] **Step 2: Write tests:** `test_control_root_inside_repo_raises`, `test_default_root_is_outside_repo_and_stable`, `test_second_lock_raises` (Review Focus 5), `test_lock_released_after_exit`; runner: `test_unreadable_output_includes_stderr`, `test_settings_inside_repo_refused` (uses a fake subprocess via monkeypatch — no real Claude).
- [ ] **Step 3: Verify:** `uv run pytest tests/unit/orchestrator tests/unit/llm -v` → pass.

---

### Task 9: The driver loop

**Files:**
- Create: `aba/orchestrator/driver.py`, `tests/fakes/fake_claude_runner.py`
- Test: `tests/integration/test_driver.py` (real git in `tmp_path`, `FakeClaudeRunner`, `FakeWorkbench`)

**Interfaces:**
- Consumes: everything above; `build_permission_settings`, `write_permission_settings`, `TOOLS_BY_ROLE` (Plan 1); `AgentInvocation`, `ClaudeRunner`, `ClaudeResult` (Plan 1).
- Produces:
  - `class RunOutcome(StrEnum)`: `ALL_ITEMS_DONE, BLOCKED, USAGE_LIMIT`
  - `class DirtyWorkingTree(RuntimeError)`
  - `Driver(repo_root: Path, control: ControlDirectory, runner: ClaudeRunner, workbench: Workbench, clock: Callable[[], datetime], user_claude_md: Path)`; `run() -> RunOutcome`
  - `ROLE_TIMEOUT_SECONDS = {CODER: 1800, REVIEWER: 900, QA: 1800}`
  - `FakeClaudeRunner(script: list[Callable[[AgentInvocation, Path], ClaudeResult]])` — each call runs the next scripted function, which may edit files in the repo to simulate the agent, and returns a result

- [ ] **Step 1: Implement `Driver.run()`** in this order:
  1. Take `RunLock`. `require_approved_plan`. `find_dangerous_git_settings` → `UntrustedRepository` if any. Construct `IntegrityGuard` (baseline) and `HardenedGit`.
  2. Load state, or create it (`run_id` from the clock, `YYYYMMDD-HHMMSS`), save, `accept_current`, commit `aba: start run <id>`.
  3. If `state.in_progress` is set: `discard_uncommitted_changes`, clear the marker, save, `accept_current`, commit `aba: discard cut-off <item> r<n> <role>`. Else if `is_dirty()`: raise `DirtyWorkingTree` (never discard user changes).
  4. Loop on `next_step` (catch `RunBlocked` → return `BLOCKED`; `None` → return `ALL_ITEMS_DONE`). For each step:
     - If the item is PENDING, `apply_outcome`-equivalent start: status CODING, round 1, `base_commit = head()`.
     - For the reviewer, first write the diff since `base_commit` to `aba/rounds/<item>/<n>-diff.patch`. Set `in_progress`, save, `accept_current`, commit `aba: begin <item> r<n> <role>`.
     - Write settings (policy gate) and instructions (context builder) into the control directory; build the prompt (prior findings = the previous round's reviewer text, QA text, and gate details for this item; reviewer gets `review_diff_path` pointing at that diff); save the prompt via `CallLog.save_prompt`.
     - Call the runner. On `ClaudeTimeout`/`ClaudeOutputUnreadable` → outcome STEP_FAILED. On `is_usage_limit` → discard uncommitted changes, clear marker, save, commit, return `USAGE_LIMIT` (no round or attempt consumed).
     - Verify (order matters): `guard.verify(allowed)` with QA allowed `{"tests/acceptance"}`, then `check_step_changes(role, item, changed, changed_files)`; violation → discard changes, STEP_FAILED with the violation text. Then `check_denials`; failing → STEP_FAILED.
     - Parse the status line (unreadable → STEP_FAILED). Coder READY → run the unit gate: pass → CODER_READY; fail → UNIT_GATE_FAILED with the gate details as the round's findings (review is skipped). Coder NEEDS_HUMAN → NEEDS_HUMAN. Reviewer SHIP → REVIEW_PASSED; SHIP WITH FIXES / DO NOT SHIP → REVIEW_FAILED. QA: run acceptance gate over the item's scenarios **and every DONE item's scenarios**; the gate result, not QA's line, decides QA_PASSED/QA_FAILED (QA's FAIL with a passing gate still fails: QA saw something).
     - Write `aba/rounds/<item>/<n>-<role>.md` (agent text + gate summary/details), append decisions to `aba/decisions.md`, append the `CallRecord`, `apply_outcome`, clear marker, save, `accept_current`, commit `aba: <item> r<n> <role> -> <outcome>`.
- [ ] **Step 2: Write integration tests** (each sets up a tmp repo from `tests/fixtures/plans/valid/`, approves it via `compute_plan_hash`, commits):
  - `test_happy_path_two_items` → `ALL_ITEMS_DONE`; state all DONE; commit messages in order; `calls.jsonl` has 6 records
  - `test_review_failure_sends_findings_to_coder` (second coder prompt contains the reviewer's text)
  - `test_unit_gate_failure_counts_as_failed_round`
  - `test_qa_pass_with_failing_gate_fails_round` and `test_qa_gate_includes_done_items_scenarios`
  - `test_three_failed_rounds_block` → `BLOCKED`, reason "round limit"
  - `test_step_failure_retries_then_blocks` (3 unreadable outputs) and `test_step_failures_do_not_consume_rounds`
  - `test_usage_limit_stops_without_consuming` then `test_rerun_after_usage_limit_resumes_same_step`
  - `test_resume_after_cut_off_step_reruns_it_once` (Review Focus 1: set marker + dirty file, run → file discarded, step run exactly once more, round unchanged)
  - `test_dirty_tree_without_marker_refuses`
  - `test_coder_touching_acceptance_tests_is_step_failure` (scripted coder writes `tests/acceptance/I1/x`; change discarded; attempt counted)
  - `test_agent_tampering_git_config_stops_before_git` (scripted agent appends a `[filter]` to `.git/config` → `IntegrityViolation` raised from the next git call; a marker file the filter would create is absent)
  - `test_denials_at_threshold_are_step_failure`
  - `test_unapproved_plan_refuses`, `test_dangerous_git_config_refuses`
  - `test_settings_and_instructions_written_outside_repo`
  - `test_decisions_appended`
- [ ] **Step 3: Verify:** `uv run pytest -q` → all pass (guardrail suite skipped).

---

### Task 10: Documentation

**Files:**
- Modify: `README.md`, `docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md`

- [ ] **Step 1: README:** status "plan 2 of 5 done"; the package table now including `orchestrator/`, `context_builder/`, `observability/`; how to run the integration tests; where a run's files land in the target repo (`aba/state.json`, `aba/rounds/`, `aba/runs/`, `aba/decisions.md`) and in `~/.aba/control/`.
- [ ] **Step 2: Spec:** record decisions this plan made that the spec left open — the JUnit report convention and `ABA_REPORT_PATH`, `/aba-reports` mount, `[<scenario id>]` test naming, `tests/acceptance/<item id>/`, the dangerous git settings list, the control directory location, the step-commit sequence (begin/outcome commits).
- [ ] **Step 3: Verify:** `uv run pytest -q` → pass; every path the README names exists.
