# ABA Plan 4: Finishing and the `aba` Command — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Finish a run properly (the final pass: fresh checkout, full suites, smoke test, packaged run, output scan), explain how a run ended (`REPORT.md`, `BLOCKED.md`), and give the user the `aba` command (`run`, `start`, `approve`, `unblock`) with a notification when a run stops.

**Architecture:** The final pass is a synthetic `final` item. It starts with a check that the driver runs itself. If the check fails, the item goes coder → reviewer → driver check, up to 3 rounds (the driver's check takes QA's place). The check (stage 5, `verify.py`) composes gates: the existing unit and acceptance gates run in a fresh checkout, plus a smoke test, a packaged run against `docker compose` (runtime adapter `ComposeStack`, validated by an allowlist over `docker compose config`), and gitleaks/Semgrep. The driver gets the check through an injected Strategy, so it stays unit-testable. One new module, `aba/cli.py`, is the user-facing edge: argument parsing, exit codes, notifications.

**Tech Stack:** Python 3.12, uv, pytest, Docker and Docker Compose (v5.1.1 here; `!reset` needs ≥ 2.24), gitleaks, Semgrep, `osascript`.

**Spec:** `docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md`: §4 (driver, state, observability, conventions), §5 (final pass), §7 (stopping and notifying), §8–9 (packaging, running), §10 (layout).

Plan 4 of 5. Out of scope: the planning skill (Plan 5), auto-wait for the usage window, phone push.

## Decided with the user (2026-12-14, before this plan)

1. **Final pass:** the driver's check replaces QA in final rounds. If the first check passes, no agent is called.
2. **Packaged run:** `plan.yaml` gains `package: {service, port}`, required for `web`/`api`. ABA connects the workbench to the stack and runs the acceptance command with `ABA_APP_URL=http://<service>:<port>`. For CLI apps the packaged run is the compose build only. Plan 5's runner config must honor `ABA_APP_URL`.
3. **Scans:** any gitleaks finding fails. Semgrep ERROR fails; WARNING and INFO go to `REPORT.md`. Rules are baked into the image. Scans cover the HEAD tree only, and suppressions are ignored or refused.
4. **Compose validation:** an allowlist over the resolved config. The final pass strips host ports.

## Calls made in this plan (check these)

- **No `bin/aba` shim.** Use `[project.scripts] aba = "aba.cli:main"` and install with `uv tool install --editable .`. The spec's layout is updated to match.
- **`aba approve` doesn't commit.** It shows the diff, asks, and re-stamps. You commit, as with any edit (`aba run` refuses a dirty tree anyway).
- **`aba unblock` commits.** It may only find `aba/BLOCKED.md` uncommitted (your guidance), and it commits that together with the state change. It refuses anything else uncommitted.
- **`BLOCKED.md` is built deterministically** from the round findings files. No extra agent call summarizes it.
- **The coder's "best guess at the cause"** is the coder's last final message, quoted. No separate field.
- **Docker going down mid-run** is a resumable stop (exit 4). The step's in-progress marker stays committed, so the next `aba run` resumes through the existing cut-off path.
- **Workbench limits:** `--pids-limit 4096 --memory 8g`. `--cap-drop` stays deferred, because builds that run as root may need capabilities.
- **Image pruning:** when a repo's workbench tag changes, ABA removes the repo's previous tag on a best-effort basis. Other repos' images are never touched.
- **The final check stops early only when install or build fails.** Otherwise every failure is reported together, so the coder can fix them in one round.

## Global Constraints

- User's rules: **implementation first, then tests**; **no commit steps**; one module per harness stage, with tests in `tests/test_<module>.py`. The only new module is `aba/cli.py`.
- Every Docker and Compose call goes through `DockerClient` on the host. Agents never get Docker.
- Agent-written text (status reasons, final messages) never reaches a shell or AppleScript as code. It is passed only as an argument.
- Nothing ABA commits may contain a secret: scanner output never includes `Secret`/`Match`, and everything goes through `Driver._redact`.
- Names: final-pass Compose project `aba-<repo identity>-final`; fresh checkout `/tmp/aba-final`; scan copy `/tmp/aba-scan` (both inside the workbench). Compose file: `docker-compose.yml` at the repo root.
- Exit codes of `aba run`: `0` all done, `1` error or refusal, `2` blocked, `3` usage limit, `4` Docker unavailable.
- Opt-in markers stay as they are: `docker` (`ABA_RUN_DOCKER_TESTS=1`) and `end_to_end` (`ABA_RUN_END_TO_END=1`). Ask the user before any run that spends Claude usage; use Sonnet.

## Review Focus

1. **Agent text injected into a notification:** a `NEEDS_HUMAN` reason containing `"` or `do shell script` must show up as text and never run. Pinned in Task 8 (`test_notification_text_is_an_argument_not_script`).
2. **Secrets from scanner output committed:** a gitleaks finding must name the file, line, and rule, never the secret. Pinned in Task 4 (`test_gitleaks_findings_never_include_secret`).
3. **Compose validated under one environment, run under another:** `${VAR}` interpolation must resolve identically for `config` and `up`. Pinned in Task 3 (the stack uses one client for both) and Task 8 (`test_start_validates_and_runs_with_same_environment`).
4. **A packaged stack left behind** (crash, kill, failed `up`): it must be torn down, and a later run must clear leftovers before starting. Pinned in Task 5 (`test_packaged_run_always_tears_down`, `test_leftover_final_stack_removed_first`).
5. **`unblock` losing work or history:** uncommitted user changes other than `BLOCKED.md` are refused, and round files are archived, never overwritten. Pinned in Task 7 (`test_unblock_refuses_other_uncommitted_changes`, `test_unblock_archives_rounds`).

---

### Task 1: Driver split, early refusals, Docker outages, workbench limits, image pruning

**Files:**
- Modify: `aba/orchestrator.py`, `aba/runtime.py`, `aba/repository.py`
- Test: `tests/test_orchestrator.py`, `tests/test_runtime.py`

**Interfaces:**
- Produces:
  - `Driver(repo_root, control, runner, clock, user_claude_md, secrets=(), final_check=None)`: the workbench moves out of the constructor. `final_check` is filled in by Task 6.
  - `Driver.prepare() -> RunOutcome | None`: the caller holds the run lock. It runs the trust checks, crash recovery, the approval check, and state creation or reconciliation. It returns `BLOCKED` or `ALL_ITEMS_DONE` when no Docker is needed, else `None`.
  - `Driver.run(workbench: Workbench) -> RunOutcome`: requires `prepare()` first.
  - `RunOutcome.DOCKER_UNAVAILABLE`
  - `open_trusted_repository(repo_root: Path, control: ControlDirectory) -> TrustedRepository(guard: IntegrityGuard, git: HardenedGit)` in `repository.py` (a Facade). It holds the trust-store and allowlist checks moved out of `Driver._refuse_untrusted_git_setup`, and raises `UntrustedRepository`.
  - `ControlDirectory.workbench_image_record_path` (`<root>/workbench-image`)
  - Constants `WORKBENCH_PIDS_LIMIT = 4096`, `WORKBENCH_MEMORY = "8g"`

- [ ] **Step 1: Implement.** `run_plan` order: approval-free checks → lock → `driver.prepare()` → return early if it gave an outcome → credentials → `WorkbenchSession` → `driver.run(workbench)`. This settles the deferred minor where approval was checked before crash recovery. `DockerUnavailable` raised inside a step ends `run` with `DOCKER_UNAVAILABLE` and leaves the committed in-progress marker and the tree as they are. The next run's cut-off recovery then stashes the leftover changes and re-runs the step. `DockerWorkbench.start` adds the two limits. `WorkbenchSession._ensure_image`: if the record holds a different tag, run `docker image rm <old>` (errors ignored), then write the current tag.
- [ ] **Step 2: Write tests:** `test_blocked_run_starts_no_docker` (`run_plan` with FakeDocker → `BLOCKED`, zero Docker calls), `test_finished_run_starts_no_docker`, `test_cut_off_step_that_changed_the_plan_recovers_before_approval_check`, `test_docker_unavailable_mid_step_is_resumable` (fake raises `DockerUnavailable` on execute → `DOCKER_UNAVAILABLE`, marker committed; second run discards and re-runs the step), `test_start_arguments` (extended: `--pids-limit 4096`, `--memory 8g`), `test_previous_image_removed_when_tag_changes`, `test_image_removal_failure_is_ignored`. Update the existing tests to the new `Driver` signature.
- [ ] **Step 3: Verify:** `uv run pytest -q` → pass.

---

### Task 2: Plan `package` field and approval tooling

**Files:**
- Modify: `aba/plan.py`, `aba/repository.py`, `schema/plan.schema.json` (regenerated), `tests/fixtures/plans/valid/aba/plan.yaml` (add `package`)
- Test: `tests/test_plan.py`, `tests/test_repository.py`

**Interfaces:**
- Produces:
  - `Package(service: str, port: int)`: `service` matches `^[a-z0-9][a-z0-9_-]*$`, and `port` is between 1 and 65535. `Plan.package: Package | None = None`, required when `app_kind` is `web` or `api` (`PlanInvalid` otherwise).
  - `FINAL_ITEM_ID = "final"` in `plan.py`, used by `RESERVED_ITEM_IDS`.
  - `PLAN_PATHS: tuple[str, ...] = ("aba/plan.yaml", "aba/workbench.Dockerfile", "docs/architecture", "docs/product")`
  - `class PlanFiles(Protocol)`: `read(relative_path: str) -> bytes | None`, `list_under(directory: str) -> list[str]`. `WorkingTreeFiles(repo_root)` lives in `plan.py`. `compute_plan_hash(repo_root, files: PlanFiles | None = None)` hashes exactly what it hashes today; the test pins this.
  - `stamp_approval(repo_root: Path, by: str, at: datetime) -> Approval`: replaces the top-level `approved:` block using the YAML node's line span (`yaml.compose`), or appends one, keeping every other line byte for byte. Afterwards `require_approved_plan` must pass.
  - In `repository.py`: `CommitFiles(git: HardenedGit, commit: str)` implementing `PlanFiles`. `HardenedGit` gains `commits_touching(paths: tuple[str, ...], limit: int = 200) -> list[str]` (newest first), `file_bytes_at(commit, path) -> bytes | None`, `files_at(commit, directory) -> list[str]`, `diff_against(commit, paths) -> str` (the working tree against the commit, with untracked files under `paths` shown in full through `git diff --no-index /dev/null <file>`).
  - `find_last_approved_commit(git: HardenedGit, plan_hash: str) -> str | None`: the newest commit whose plan files hash to `plan_hash`.

- [ ] **Step 1: Implement.** Regenerate the schema with `uv run python -m aba.plan`.
- [ ] **Step 2: Write tests:** `test_web_plan_requires_package`, `test_cli_plan_package_optional`, `test_package_port_out_of_range`, `test_hash_unchanged_by_refactor` (a fixed fixture's hash equals the value recorded before the change), `test_stamp_approval_replaces_block_and_keeps_comments`, `test_stamp_approval_appends_when_missing`, `test_stamped_plan_is_approved`, `test_last_approved_commit_found_after_later_edits`, `test_no_approved_commit_returns_none`, `test_diff_shows_untracked_plan_file`.
- [ ] **Step 3: Verify:** `uv run pytest -q` → pass.

---

### Task 3: Compose validation and the Compose stack

**Files:**
- Modify: `aba/verify.py`, `aba/runtime.py`
- Create: `tests/fixtures/compose/web_resolved.json` (real `docker compose config --format json` output for the Task 5 fixture app)
- Test: `tests/test_verify.py`, `tests/test_runtime.py`, `tests/test_runtime_docker.py`

**Interfaces:**
- Produces:
  - `COMPOSE_FILE = "docker-compose.yml"`
  - `check_compose_config(resolved: dict, repo_root: Path) -> list[str]` in `verify.py`. Each finding names a key path (`services.web.privileged is not allowed`), and an empty list means accepted. Allowlist:
    - top level: `name`, `services`, `networks`, `volumes`, `x-*`
    - service: `image`, `build`, `command`, `entrypoint`, `environment`, `env_file`, `ports`, `expose`, `depends_on`, `volumes`, `networks`, `restart`, `healthcheck`, `working_dir`, `user`, `labels`, `init`, `stop_grace_period`, `stop_signal`, `tmpfs`, `read_only`, `pull_policy`, `profiles`, `hostname`, `extra_hosts`, `ulimits`, `shm_size`, `platform`
    - build: `context`, `dockerfile`, `dockerfile_inline`, `args`, `target`, `labels`, plus `network` only when it is `default`
    - networks: `name`, `driver` (only `bridge`), `internal`, `labels`; never `external`
    - volumes: `name`, `labels`, `driver` (only `local`); no `driver_opts`, never `external`
    - service volume entries: `bind` only when the source, resolved on the host, is inside the repo and isn't the Docker socket; `volume` only when it names a declared volume; `tmpfs`
    - `build.context` and every `env_file` path resolve inside the repo, and the context isn't a URL
    - plus any key that `docker compose config` itself adds during normalization, recorded in Step 1
  - `describe_compose_rules(plan: Plan) -> str`: plain-language rules for the prompts (Task 6)
  - `class ComposeInvalid(RuntimeError)`, `final_project_name(repo_root) -> str` (`aba-<identity>-final`)
  - `ComposeStack(docker: DockerClient, repo_root: Path, project_name: str | None, override_path: Path | None)` with:
    - `resolved_config() -> dict` (`compose -f <repo>/docker-compose.yml [-p] [-f override] config --format json`; `ComposeInvalid` on failure)
    - `write_ports_reset_override(service_names) -> None` (`services: {<s>: {ports: !reset []}}`)
    - `up(timeout_seconds) -> DockerResult` (`up --build -d --wait --wait-timeout <n>`)
    - `build(timeout_seconds) -> DockerResult`
    - `connect(workbench_name, service) -> None` (finds the container with `compose ps -q <service>`, then runs `docker network connect` for each of its networks, from `docker inspect`)
    - `down() -> None` (disconnects whatever it connected, then `down -v --remove-orphans`; errors go to stderr, nothing raises)
    - `CliDockerClient(environment: dict[str, str] | None = None)`: `None` keeps today's minimal environment

- [ ] **Step 1: Capture the real resolved output.** Write the Task 5 fixture's `docker-compose.yml`, then run `docker compose config --format json` and save the result as the JSON fixture. Add every key that compose added during normalization to the allowlist and record each one in the ledger. Check that `docker compose version` is at least 2.24.
- [ ] **Step 2: Implement.**
- [ ] **Step 3: Write tests:** `test_typical_web_compose_accepted` (the JSON fixture), and `test_compose_refusals` parametrized over: `privileged`, `cap_add`, `network_mode: host`, `pid: host`, `ipc: host`, a Docker socket bind, a bind outside the repo, a bind through a symlink that escapes the repo, a build context outside the repo, a URL context, `build.ssh`, `build.secrets`, `build.network: host`, an `env_file` outside the repo, a volume with `driver_opts`, an external network, top-level `secrets`, `container_name`, `security_opt`, `devices`. Also `test_unknown_key_refused`, `test_stack_arguments` (FakeDocker argv: `-p`, override, `--wait`), `test_down_disconnects_and_never_raises`. Docker-marked: `test_resolved_config_of_fixture_app_passes`.
- [ ] **Step 4: Verify:** `uv run pytest -q` → pass; `ABA_RUN_DOCKER_TESTS=1 uv run pytest tests/test_runtime_docker.py -k compose -v` → pass.

---

### Task 4: Output scanners

**Files:**
- Modify: `workbench/base.Dockerfile`, `aba/verify.py`
- Test: `tests/test_verify.py`, `tests/test_runtime_docker.py`

**Interfaces:**
- Produces:
  - Image: `gitleaks` pinned version (release tarball chosen by `TARGETARCH`), `semgrep` pinned version in a venv at `/opt/semgrep` (adds `python3-venv`), and the `p/default` rules saved at build time to `/opt/semgrep/rules/default.yml`.
  - `SCAN_DIRECTORY = "/tmp/aba-scan"`, `SEMGREP_RULES = "/opt/semgrep/rules/default.yml"`
  - `@dataclass(frozen=True) ScanResult(gate: GateResult, notes: tuple[str, ...])`: `notes` are the Semgrep WARNING and INFO findings for `REPORT.md`
  - `run_output_scan(workbench: Workbench) -> ScanResult`
  - `parse_gitleaks_report(text: str) -> list[str]`: `"<File>:<StartLine> <RuleID>: <Description>"`, never `Secret` or `Match`
  - `parse_semgrep_report(text: str) -> tuple[list[str], list[str]]`: (ERROR findings, other findings), each `"<path>:<line> <check_id>: <message>"`, with the scan directory prefix removed
  - `class FinalCheckError(RuntimeError)`: infrastructure failure, meaning the scanner is missing or wrote no report. The driver treats it as a step failure (Task 6).

- [ ] **Step 1: Pick versions.** Choose the newest gitleaks and Semgrep releases, then confirm a way to download the `p/default` rules as YAML during `docker build`. If the rules can't be fetched offline as a file, stop and discuss.
- [ ] **Step 2: Implement.** Commands run in the workbench: `rm -rf` the scan directory, then `git -c safe.directory='*' clone -q --no-hardlinks /workspace <dir>` (a clone, not `git archive`, because agent-written `export-ignore` could hide files from an archive), then remove `<dir>/.git`, `.semgrepignore`, `.gitleaksignore`, and `.gitleaks.toml`. Next, `gitleaks dir <dir> --no-banner --redact --report-format json --report-path /aba-reports/gitleaks.json --exit-code 0` and `SEMGREP_SEND_METRICS=off semgrep scan --config <rules> --disable-nosem --metrics off --json --output /aba-reports/semgrep.json <dir>`. Finally, `grep -rl 'gitleaks:allow' <dir>` turns each file it lists into a finding. Quiesce after the scans.
- [ ] **Step 3: Write tests:** `test_gitleaks_findings_never_include_secret` (the report has `"Secret": "hunter2-xyz"` and the finding text lacks it), `test_semgrep_error_fails_warning_is_note`, `test_scan_commands_ignore_suppressions` (the command strings contain `--disable-nosem` and remove the ignore files), `test_gitleaks_allow_comment_is_a_finding`, `test_missing_report_raises_final_check_error`. Docker-marked: `test_scanners_find_planted_secret_despite_suppressions` (real image; a repo with an AWS-style key, a `.gitleaksignore` listing it, and a `# nosemgrep` line → both findings reported).
- [ ] **Step 4: Verify:** unit → pass; Docker-marked → pass (rebuilds the base image).

---

### Task 5: The final check

**Files:**
- Modify: `aba/verify.py`
- Create: `tests/fixtures/apps/hello_web/` (a stdlib Python HTTP app with one unit test and one acceptance test tagged `[S1]` under `tests/acceptance/I1/`, which uses `ABA_APP_URL` when set and otherwise starts the server itself; plus `Dockerfile`, `docker-compose.yml`, `aba/plan.yaml` with `package: {service: web, port: 8000}`)
- Test: `tests/test_verify.py`, `tests/test_runtime_docker.py`

**Interfaces:**
- Consumes: `run_unit_test_gate`, `run_acceptance_gate`, `ComposeStack`, `check_compose_config`, `run_output_scan`.
- Produces:
  - `FINAL_CHECKOUT = "/tmp/aba-final"`, `SMOKE_SETTLE_SECONDS = 15`, `SMOKE_STOP_SECONDS = 30`, `COMPOSE_UP_TIMEOUT_SECONDS = 600`
  - The existing gates gain `directory: str = WORKBENCH_REPO_MOUNT` (each command becomes `cd <directory> && <command>`). `run_acceptance_gate` also gains `extra_environment: dict[str, str] | None = None`.
  - `GateResult.scenario_outcomes: tuple[tuple[str, str], ...] = ()`, filled in by the acceptance gate with `passed`/`failed`/`missing`/`skipped` per scenario
  - `@dataclass(frozen=True) FinalCheckResult(passed: bool, sections: tuple[tuple[str, GateResult], ...], workbench_scenarios: dict[str, str], packaged_scenarios: dict[str, str], app_url: str | None, notes: tuple[str, ...])`, where `app_url` is `http://localhost:<published port>` when the package service publishes one
  - `run_final_check(workbench: Workbench, plan: Plan, stack: ComposeStack) -> FinalCheckResult`
  - `FinalCheck = Callable[[Workbench, Plan], FinalCheckResult]`: the Strategy type the driver takes

- [ ] **Step 1: Implement.** The sections, in order:
  1. **Fresh checkout:** clone into `FINAL_CHECKOUT` (as in Task 4), then `install` and `build`. If this fails, return at once with this section only.
  2. **Unit tests** in the checkout.
  3. **Acceptance tests** in the checkout, covering every scenario in the plan.
  4. **Smoke test.** For `cli`: `start` must exit 0 within 60 s, then `stop` must exit 0. For `web`/`api`: run `start` in the background; after `SMOKE_SETTLE_SECONDS` it must still be running; `stop` must exit 0; and within `SMOKE_STOP_SECONDS` the process must be gone. Quiesce afterwards.
  5. **Packaged run.** First `stack.down()` to clear any leftover stack. Then: `docker-compose.yml` must exist; `resolved_config`; `check_compose_config`; and `package.service` must be among the services. For `cli`, `build` only. For `web`/`api`: write the ports-reset override, `up`, `connect(workbench.name, service)`, then the acceptance gate in the checkout with `ABA_APP_URL=http://<service>:<port>`. Always `down()` in `finally`.
  6. **Output scan.**

  Every finding goes into its section's `GateResult`, and `passed` means every section passed. `ComposeInvalid` is a finding for the coder. Docker or scanner infrastructure failures raise `FinalCheckError`.
- [ ] **Step 2: Write tests** (FakeWorkbench + FakeDocker): `test_sections_run_in_order_in_fresh_checkout`, `test_install_failure_stops_early`, `test_failures_from_all_sections_reported_together`, `test_acceptance_covers_every_scenario`, `test_smoke_start_exiting_early_fails`, `test_cli_smoke_requires_exit_zero`, `test_packaged_run_sets_app_url`, `test_packaged_run_always_tears_down` (failed `up`, then a raising acceptance gate), `test_leftover_final_stack_removed_first`, `test_compose_findings_skip_up`, `test_cli_packaged_run_builds_only`, `test_unknown_package_service_is_a_finding`, `test_app_url_from_published_port`. Docker-marked: `test_final_check_passes_for_hello_web` and `test_final_check_fails_for_privileged_compose` (fixture variant).
- [ ] **Step 3: Verify:** unit → pass; `ABA_RUN_DOCKER_TESTS=1 uv run pytest tests/test_runtime_docker.py -k final -v` → pass; `docker ps -a`, `docker network ls`, and `docker volume ls` show nothing named `aba-*-final*` afterwards.

---

### Task 6: The final item in the run

**Files:**
- Modify: `aba/run_state.py`, `aba/orchestrator.py`, `aba/context_builder.py`, `aba/plan.py`, `prompts/coder.md`, `prompts/reviewer.md`
- Test: `tests/test_run_state.py`, `tests/test_orchestrator.py`, `tests/test_context_builder.py`

**Interfaces:**
- Consumes: `FinalCheck`, `FinalCheckResult`, `FinalCheckError`, `describe_compose_rules`, `FINAL_ITEM_ID`.
- Produces:
  - `new_run_state` includes `final`. `_reconcile_with_plan` adds `final` to older states and never counts it as a dropped item.
  - `NextStep.is_final_check: bool = False`. `next_step` handles the plan items first. Then for `final`: `PENDING` or `QA` → the final check; `CODING` → coder; `REVIEW` → reviewer; `DONE` → `None`.
  - `apply_final_check(state, passed: bool, head: str) -> RunState`: from `PENDING`, a pass → `DONE`, a failure → `CODING`, round 1, `base_commit=head`; from `QA`, a pass → `DONE`, a failure → next round, or `BLOCKED` (`round limit`) after round 3. `STEP_FAILED` also applies to `final` while it is `PENDING`.
  - `final_item(plan: Plan) -> Item` in `plan.py`: id `final`, title `Final pass`, a fixed description (fix what the final check found; fix packaging without touching tests), and acceptance = every scenario.
  - The final check's findings go to `aba/rounds/final/<round>-final-check.md`, so the initial check is `0-final-check.md`. `_prior_findings` also reads `<round-1>-final-check.md`.
  - New prompt placeholder `$packaging_rules` (coder and reviewer) = `describe_compose_rules(plan)`.
  - `run_plan` wires `final_check=lambda workbench, plan: run_final_check(workbench, plan, ComposeStack(docker, repo, final_project_name(repo), control.root / "compose-final.override.yml"))`.

- [ ] **Step 1: Implement.** The final check step commits a `begin final r<n> final-check` marker (`StepMarker` role `qa`), quiesces, and runs the Strategy. On `FinalCheckError` the step fails and the tree is discarded; otherwise `_check_after_gate` restores whatever the check wrote. It then writes the findings and applies `apply_final_check`. The final coder and reviewer use `final_item(plan)` and all scenarios. Coder prompt: a "Packaging" section with `$packaging_rules`. Reviewer prompt: check `Dockerfile` and `docker-compose.yml` changes against `$packaging_rules`.
- [ ] **Step 2: Write tests:** `test_final_follows_last_item`, `test_final_check_pass_from_pending_is_done`, `test_final_check_fail_starts_round_1_with_base_commit`, `test_final_round_limit_blocks`, `test_old_state_without_final_gets_it`, `test_clean_final_check_calls_no_agent`, `test_failed_final_check_goes_coder_reviewer_check` (FakeClaudeRunner + fake Strategy failing once: the coder's prompt contains the check's findings), `test_final_check_error_is_step_failure`, `test_final_coder_prompt_lists_every_scenario`, `test_packaging_rules_in_coder_and_reviewer_prompts`.
- [ ] **Step 3: Verify:** `uv run pytest -q` → pass.

---

### Task 7: `REPORT.md`, `BLOCKED.md`, and unblocking

**Files:**
- Modify: `aba/observability.py`, `aba/orchestrator.py`, `aba/run_state.py`
- Test: `tests/test_observability.py`, `tests/test_orchestrator.py`, `tests/test_run_state.py`

**Interfaces:**
- Produces:
  - `ItemState.guidance_path: str | None = None`, `ItemState.unblock_count: int = 0` (the defaults keep old state files loadable)
  - `unblock_item(state, item_id, guidance_path: str) -> RunState`: requires `BLOCKED`. If the item has a `base_commit` it goes to `CODING`, round 1; otherwise (`final` blocked before any round) it goes back to `PENDING`, round 0. Either way it clears the reason and attempts, sets the guidance, and increments `unblock_count`.
  - `@dataclass(frozen=True) RoundRecord(round: int, step: str, outcome: str, reason: str, final_message: str)` and `read_round_records(directory: Path) -> list[RoundRecord]`, which parses the driver's own findings format (`# <item> round <n>: <step> -> <outcome>`, `Reason:`, `## Agent's final message`).
  - In `observability.py`:
    - `render_blocked(item_id: str, reason: str, rounds: list[RoundRecord], summary: RunSummary, repo_name: str) -> str`. Sections: what is blocked and why; what was tried, per round (step, outcome, reason); the coder's last account (its last final message, truncated to 3000 characters); what is needed (by cause: the `NEEDS_HUMAN` reason, the round limit, or repeated step failures, meaning infrastructure); how to continue (fix and commit, `aba approve` if the plan changed, write under `## Your guidance`, `aba unblock <repo> <item>`); the run summary.
    - `render_report(plan: Plan, state: RunState, final: FinalCheckResult, decisions: str, summary: RunSummary, repo_name: str) -> str`. Sections: outcome; how to run (`aba start <repo>`, `docker compose up`, `final.app_url` or the plan's `start` command for CLI apps); scenario results (id, description, owner, workbench, packaged); items (rounds, unblocks); decisions; scan notes; run summary.
  - `unblock(repo_root: Path, item_id: str, clock=datetime.now) -> None` in `orchestrator.py`: lock → `open_trusted_repository` → committed state → the item must be `BLOCKED` → the only uncommitted change allowed is `aba/BLOCKED.md` → move `aba/BLOCKED.md` and the top-level files in `aba/rounds/<item>/` into `aba/rounds/<item>/blocked-<k>/` → `unblock_item` → verify integrity (`aba` allowed) → commit `aba: unblock <item>`.

- [ ] **Step 1: Implement.** When an outcome turns an item `BLOCKED`, the driver writes `aba/BLOCKED.md` in the same commit. When `final` reaches `DONE`, it writes `aba/REPORT.md` in the same commit, so neither can be lost to a crash. Both go through `_write_repo_file` (redacted). The coder's prompt gets `user_guidance` = the text at `guidance_path` when it is set.
- [ ] **Step 2: Write tests:** `test_blocked_md_in_the_blocking_commit` (round limit: three rounds with reasons, the coder's last message, the guidance heading), `test_needs_human_blocked_md_names_the_reason`, `test_step_failure_blocked_md_points_at_infrastructure`, `test_report_in_the_final_commit` (sections, one row per scenario, decisions copied, run summary), `test_report_how_to_run_uses_app_url`, `test_unblock_resets_item_and_records_guidance`, `test_unblock_archives_rounds`, `test_unblock_refuses_other_uncommitted_changes`, `test_unblock_refuses_item_not_blocked`, `test_unblocked_coder_gets_guidance`, `test_unblock_final_blocked_at_check_returns_to_check`, `test_round_records_parse_driver_findings`.
- [ ] **Step 3: Verify:** `uv run pytest -q` → pass.

---

### Task 8: The `aba` command and notifications

**Files:**
- Create: `aba/cli.py`, `tests/test_cli.py`
- Modify: `pyproject.toml` (`[project.scripts] aba = "aba.cli:main"`)

**Interfaces:**
- Consumes: `run_plan`, `unblock`, `stamp_approval`, `find_last_approved_commit`, `open_trusted_repository`, `ComposeStack`, `check_compose_config`.
- Produces:
  - `main(argv: list[str] | None = None) -> int`, with argparse subcommands:
    - `run <repo>`: calls `run_plan`, prints one plain line per outcome, notifies, and returns the exit code (Global Constraints). Known refusals (`PlanNotApproved`, `PlanChangedSinceApproval`, `PlanInvalid`, `DirtyWorkingTree`, `UntrustedRepository`, `RunAlreadyActive`, `WorkbenchDockerfileInvalid`, `WorkbenchBuildFailed`) print one line to stderr and return 1, with no traceback; `DockerUnavailable` returns 4. Any other exception notifies "ABA run crashed" and is re-raised (fail loudly).
    - `start <repo>`: `CliDockerClient(environment=dict(os.environ))` → `ComposeStack(project_name=None, override_path=None).resolved_config()` → `check_compose_config`. If there are findings, print them and return 1 without running anything. Otherwise run `docker compose -f <repo>/docker-compose.yml up --build` in the foreground with the same environment, inheriting the terminal, and return its exit code.
    - `approve <repo> [--yes] [--by NAME]`: takes the lock and calls `open_trusted_repository`. It prints the diff since `find_last_approved_commit`, or the whole set of plan files on first approval. It asks `Approve this plan? [y/N]`, and refuses when stdin isn't a TTY and `--yes` wasn't given. Then `stamp_approval(by = --by or getpass.getuser())`, and it prints "Approved. Commit it, then run `aba run <repo>`."
    - `unblock <repo> <item>`: calls `unblock`, then prints "Unblocked <item>. Run `aba run <repo>` to continue."
  - `class Notifier(Protocol)`: `notify(title: str, message: str) -> None`. `MacNotifier` writes `\a` to stderr, then on macOS runs `osascript -e 'on run argv' -e 'display notification (item 2 of argv) with title (item 1 of argv)' -e 'end run' <title> <message>`. The message is truncated to 200 characters, and a failure prints a warning without raising. The `run` subcommand notifies on every outcome.

- [ ] **Step 1: Implement.**
- [ ] **Step 2: Write tests:** `test_exit_code_per_outcome` (monkeypatched `run_plan`), `test_known_refusal_prints_one_line`, `test_unexpected_error_notifies_and_raises`, `test_notification_text_is_an_argument_not_script` (a recorded argv with the reason `"; do shell script "touch /tmp/x` appears only as the last argument, never inside an `-e`), `test_notifier_failure_does_not_raise`, `test_approve_with_yes_stamps_and_shows_diff`, `test_approve_without_tty_or_yes_refuses`, `test_approve_first_time_shows_whole_plan`, `test_start_refuses_invalid_compose_without_up`, `test_start_validates_and_runs_with_same_environment`, `test_unblock_prints_next_step`.
- [ ] **Step 3: Verify:** `uv run pytest -q` → pass; `uv run aba --help` lists the four subcommands.

---

### Task 9: End to end, documentation, handoff

**Files:**
- Modify: `tests/fixtures/plans/word_count/aba/plan.yaml` (I1's description also asks for a `Dockerfile` and `docker-compose.yml`), `tests/test_end_to_end.py`, `README.md`, the spec, `docs/superpowers/HANDOFF.md`

- [ ] **Step 1: End-to-end test.** Extend the word_count run so that `final` is `DONE`, `aba/REPORT.md` has rows for S1 and S2, the tree is clean, and no `aba-*` containers or networks (the final project's included) remain. It runs once, on Sonnet, with the user's go-ahead.
- [ ] **Step 2: README.** Cover installation (`uv tool install --editable .`), the four commands with their exit codes, what the final pass does, the compose rules, the scanners and their versions, notifications, and the new Docker resources (the final project and its volumes) with how to remove them.
- [ ] **Step 3: Spec.** Record: the final pass flow (the driver check replaces QA), `package` and the `ABA_APP_URL` contract (added to "Required of Plan 5", together with the packaging item owning no QA-testable Docker scenario), the compose allowlist and the ports reset, the scan policy, `BLOCKED.md`/`REPORT.md` contents, unblock archiving, exit codes, the resumable Docker outage, resource limits, image pruning, and no `bin/aba`.
- [ ] **Step 4: Handoff.** Plan 4 is done; Plan 5's contract additions; the deferred minors still open.
- [ ] **Step 5: Verify:** `uv run pytest -q` → pass.
