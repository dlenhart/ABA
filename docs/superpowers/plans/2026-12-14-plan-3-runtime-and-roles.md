# ABA Plan 3: Runtime and Roles — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make ABA run for real: build the per-app workbench image, start Postgres/Redis, drive the workbench through Docker (including quiescing leftover processes), write the real coder/reviewer/QA prompts, wire everything into one entry point, and prove it with a first end-to-end build of a tiny app.

**Architecture:** Stage 4 (runtime) gets real adapters behind the existing `Workbench` port: an image recipe built from a base Dockerfile plus toolchain fragments, a `DockerClient` port over the `docker` CLI, a services manager, and a `DockerWorkbench`. A `WorkbenchSession` context manager owns the lifecycle (network → services → image → workbench → teardown), the Facade the composition root uses. The driver gains one call, `quiesce()`, after every agent call and before every gate.

**Tech Stack:** Python 3.12, uv, pytest, Docker (Desktop on macOS, linux/arm64 and amd64), Playwright's official image as the base.

**Spec:** `docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md` — §3 (workbench, backing services), §4 (driver, conventions settled in Plan 2, including "Required of Plan 3"), §5 (roles), Vocabulary.

Plan 3 of 5. Out of scope: final pass, packaging run, scans, `REPORT.md`/`BLOCKED.md`, CLI, notifications (Plan 4); planning skill (Plan 5).

## Global Constraints

- User's rules: **implementation first, then tests**; **no commit steps**.
- Agents never get the Docker socket; every Docker call is made by ABA on the host through `DockerClient`.
- Workbench mounts come only from `aba.runtime` (protected paths read-only) plus one reports mount: host `<control root>/reports` → `/aba-reports` (read-write). Nothing else from the host.
- Names, all derived from `workbench_name_for(repo)` = `aba-<slug>-workbench`: network `aba-<slug>-net`, services `aba-<slug>-postgres` / `aba-<slug>-redis`, volumes `aba-<slug>-postgres-data` / `aba-<slug>-redis-data`, image `aba-workbench:<12 hex of recipe hash>`.
- The workbench runs with `--init` and main process `sleep infinity`, working directory `/workspace`.
- Service credentials are generated per repo, stored in `<control root>/services.env` (mode 600), never in the target repo.
- Opt-in test markers: `docker` (real Docker, no Claude; `ABA_RUN_DOCKER_TESTS=1`) and `end_to_end` (real Docker and real Claude; `ABA_RUN_END_TO_END=1`). Default `uv run pytest` runs neither.
- Command output kept in results: last 4000 characters.

## Review Focus

1. **Timeouts that leave work running:** a gate or agent command that times out must not leave processes writing into the repo or `/aba-reports` afterward. Pinned in Task 4 (`test_timeout_quiesces`) and Task 6.
2. **A dead or missing workbench** (Docker restarted, container removed mid-run): must become a step failure with a clear reason, not a crash or a hang. Pinned in Task 4 and Task 6.
3. **Teardown after a crash:** a run that raises must still stop the workbench and services, and a second run must not trip over leftover containers or networks. Pinned in Task 5.
4. **Playwright version drift:** the browsers in the image must match the `@playwright/test` the app installs, or every web acceptance test fails for a reason no agent can fix. Pinned in Task 1 (image exposes `ABA_PLAYWRIGHT_VERSION`) and Task 7 (QA prompt pins it).
5. **Secrets in the repo:** service passwords must never be written into the target repo or a committed file. Pinned in Task 3.

---

### Task 1: Workbench image recipe

**Files:**
- Create: `workbench/base.Dockerfile`, `workbench/toolchains/{node,python,go,rust,dotnet}.Dockerfile`
- Create: `aba/runtime/image_recipe.py`
- Test: `tests/unit/runtime/test_image_recipe.py`, `tests/docker/test_image_build.py` (marker `docker`), `tests/docker/__init__.py`

**Interfaces:**
- Produces:
  - `PLAYWRIGHT_VERSION: str` (verified in step 1) and `BASE_IMAGE = f"mcr.microsoft.com/playwright:v{PLAYWRIGHT_VERSION}-noble"`
  - `@dataclass(frozen=True) ImageRecipe(dockerfile: str, tag: str)`
  - `image_recipe(toolchains: tuple[str, ...]) -> ImageRecipe` — base text, then one fragment per toolchain in the plan's order with `ARG <NAME>_VERSION=<version>` substituted; tag = `aba-workbench:` + first 12 hex of sha256 of the Dockerfile text
  - `class UnsupportedToolchain(ValueError)`

- [ ] **Step 1: Pick and record the base image.** Find the newest `mcr.microsoft.com/playwright:v<X.Y.Z>-noble` tag that has both linux/arm64 and linux/amd64 (`docker manifest inspect`). Set `PLAYWRIGHT_VERSION`. If none can be confirmed, stop and discuss.
- [ ] **Step 2: Write the Dockerfiles.** `base.Dockerfile`: `FROM` the base image; install `git`, `curl`, `ca-certificates`, `build-essential`, `unzip`, `postgresql-client`, `redis-tools`; `ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright ABA_PLAYWRIGHT_VERSION=<version>`; `WORKDIR /workspace`. Fragments install exactly the requested version from the official source: node (nodejs.org tarball to `/usr/local`), python (`uv python install` then put it first on `PATH`, plus `uv` itself), go (go.dev tarball), rust (rustup with `--default-toolchain <version>`), dotnet (`dotnet-install.sh --version` or `--channel`). Each fragment selects the architecture from `TARGETARCH`.
- [ ] **Step 3: Implement `image_recipe`.**
- [ ] **Step 4: Write tests.** Unit: `test_recipe_starts_from_pinned_base`, `test_fragments_follow_plan_order`, `test_version_substituted`, `test_tag_is_content_hash` (same input → same tag; different version → different tag), `test_unknown_toolchain_raises`. Docker-marked: `test_python_image_builds_and_runs` (build for `python@3.12`, `python3 --version` prints 3.12, `node --version` works, `echo $ABA_PLAYWRIGHT_VERSION` matches).
- [ ] **Step 5: Verify:** `uv run pytest tests/unit/runtime -v` → pass; `ABA_RUN_DOCKER_TESTS=1 uv run pytest tests/docker/test_image_build.py -v` → pass.

---

### Task 2: Docker client port

**Files:**
- Create: `aba/runtime/docker_client.py`, `tests/fakes/fake_docker.py`
- Test: `tests/unit/runtime/test_docker_client.py`

**Interfaces:**
- Produces:
  - `DockerResult(exit_code: int, stdout: str, stderr: str, timed_out: bool)`
  - `class DockerClient(Protocol)`: `run(arguments: list[str], timeout_seconds: int, stdin: str | None = None) -> DockerResult`
  - `class CliDockerClient`: real implementation via `subprocess.run(["docker", *arguments])`, minimal environment (`HOME`, `PATH`, `DOCKER_HOST` if set); on timeout returns `timed_out=True` (never raises for that)
  - `class DockerUnavailable(RuntimeError)` raised by `CliDockerClient` when the daemon can't be reached (stderr contains "Cannot connect to the Docker daemon")
  - `FakeDocker(responses: dict[str, list[DockerResult]] | None)`: records every argument list; returns a scripted result keyed by the first argument (`"exec"`, `"run"`, …) or a default success

- [ ] **Step 1: Implement.**
- [ ] **Step 2: Write tests:** `test_unreachable_daemon_raises` (monkeypatched subprocess), `test_timeout_returns_timed_out`, `test_environment_is_minimal`.
- [ ] **Step 3: Verify:** `uv run pytest tests/unit/runtime -v` → pass.

---

### Task 3: Backing services

**Files:**
- Create: `aba/runtime/services.py`
- Test: `tests/unit/runtime/test_services.py`, `tests/docker/test_services.py` (marker `docker`)

**Interfaces:**
- Consumes: `Service` (Plan 2), `DockerClient`.
- Produces:
  - `ServiceNames(network, container, volume)` via `service_names(workbench_name: str, service_name: str)` and `network_name(workbench_name) -> str`
  - `load_or_create_credentials(control_root: Path) -> dict[str, str]` — reads `services.env`, else generates `POSTGRES_PASSWORD` (32 urlsafe chars via `secrets`) and writes the file with mode 600
  - `ServiceManager(docker: DockerClient, workbench_name: str, credentials: dict[str, str])`: `ensure_network() -> str`, `start(services: tuple[Service, ...]) -> dict[str, str]` (returns the environment for the workbench: `DATABASE_URL=postgresql://aba:<password>@<container>:5432/app`, `REDIS_URL=redis://<container>:6379/0`), `stop_all() -> None`, `remove_network() -> None`
  - `class ServiceFailedToStart(RuntimeError)`
  - Images: `postgres:<version>`, `redis:<version>`. Health: `pg_isready -U aba -d app` and `redis-cli ping` via `docker exec`, polled every 1 s up to 60 s.

- [ ] **Step 1: Implement.** Containers join only the private network (`docker network create --internal` is **not** used: the workbench needs the internet, so the network is a normal bridge that only ABA's containers join; services publish no ports). An existing container with the right name is removed and recreated (leftover from a crashed run); the named volume is kept so data survives between runs.
- [ ] **Step 2: Write tests.** Unit (FakeDocker): `test_postgres_run_arguments` (exact `docker run` argv: name, network, volume, env, image; no `-p`), `test_redis_run_arguments`, `test_environment_urls`, `test_leftover_container_is_replaced`, `test_health_timeout_raises`, `test_credentials_file_mode_600_and_reused`, `test_credentials_never_inside_repo` (control root inside repo → `ValueError`) (Review Focus 5). Docker-marked: `test_postgres_and_redis_become_healthy_and_stop`.
- [ ] **Step 3: Verify:** unit → pass; `ABA_RUN_DOCKER_TESTS=1 uv run pytest tests/docker/test_services.py -v` → pass.

---

### Task 4: Docker workbench

**Files:**
- Create: `aba/runtime/docker_workbench.py`
- Modify: `aba/runtime/workbench.py` (port gains `quiesce()`; `WorkbenchUnavailable`)
- Modify: `tests/fakes/fake_workbench.py` (records `quiesce`)
- Test: `tests/unit/runtime/test_docker_workbench.py`, `tests/docker/test_docker_workbench.py` (marker `docker`)

**Interfaces:**
- Consumes: `workbench_mount_arguments`, `prepare_protected_directories` (Plan 1), `DockerClient`, `REPORTS_MOUNT`.
- Produces:
  - On the `Workbench` port: `quiesce() -> None` — stop every process in the workbench except its init and main process; `class WorkbenchUnavailable(RuntimeError)`
  - `DockerWorkbench(docker: DockerClient, repo_root: Path, reports_directory: Path, image: str, network: str, environment: dict[str, str])` with `name`, `start() -> None`, `stop() -> None`, and the port methods
  - `start` argv: `run -d --init --name <name> --network <network> -w /workspace <workbench mounts> --mount type=bind,src=<reports>,dst=/aba-reports -e K=V… <image> sleep infinity`; an existing container with the name is removed first
  - `execute` argv: `exec -w /workspace -e K=V… <name> sh -c <command>`; on timeout → `quiesce()` then `CommandResult(124, tail, True)`; when the container isn't running → `WorkbenchUnavailable`
  - `quiesce` argv: `exec <name> sh -c 'kill -KILL -1 2>/dev/null; true'` (kills every process but PID 1 and itself), then waits until `ps` in the container shows only init, `sleep infinity`, and the `ps` itself, up to 10 s
  - `read_report` / `clear_report` read and delete `<reports_directory>/<name>` on the host directly (the mount makes it the same file)

- [ ] **Step 1: Implement.** `reports_directory` must be outside the repo (`ValueError` otherwise).
- [ ] **Step 2: Write tests.** Unit (FakeDocker): `test_start_arguments` (includes every read-only mount from `workbench_mount_arguments`, the reports mount, `--init`, no Docker socket), `test_execute_arguments`, `test_timeout_quiesces` (Review Focus 1), `test_not_running_raises_unavailable` (Review Focus 2), `test_reports_read_from_host`, `test_reports_directory_inside_repo_raises`. Docker-marked (alpine image is enough): `test_quiesce_stops_background_writer` (start `sh -c 'while true; do date >> /workspace/tick; sleep 0.2; done' &` via execute, quiesce, file stops growing), `test_execute_runs_in_workspace`, `test_protected_paths_read_only` (reuses the Plan 1 assertion through this adapter).
- [ ] **Step 3: Verify:** unit → pass; docker-marked → pass.

---

### Task 5: Workbench session (lifecycle Facade)

**Files:**
- Create: `aba/runtime/session.py`
- Test: `tests/unit/runtime/test_session.py`, `tests/docker/test_session.py` (marker `docker`)

**Interfaces:**
- Consumes: Tasks 1–4; `Plan`; `ControlDirectory` (Plan 2).
- Produces:
  - `WorkbenchSession(docker: DockerClient, plan: Plan, repo_root: Path, control: ControlDirectory)` — context manager; `__enter__` returns the started `DockerWorkbench`: ensure image (build only if `docker image inspect <tag>` fails), prepare protected directories, ensure network, start services, start workbench with the services' environment; `__exit__` always stops the workbench and services and removes the network, even when the body raised (errors during teardown are logged to stderr and don't mask the original exception)
  - `ControlDirectory.reports_directory` property (`<root>/reports`)

- [ ] **Step 1: Implement.**
- [ ] **Step 2: Write tests.** Unit (FakeDocker): `test_enter_order` (image inspect → build only when missing → network → services → workbench), `test_existing_image_not_rebuilt`, `test_teardown_runs_when_body_raises` (Review Focus 3), `test_teardown_error_does_not_mask_original`. Docker-marked: `test_second_session_after_crash_starts_cleanly` (enter, raise, enter again: no name conflicts).
- [ ] **Step 3: Verify:** unit → pass; docker-marked → pass.

---

### Task 6: Driver uses quiesce and survives a dead workbench

**Files:**
- Modify: `aba/orchestrator/driver.py`
- Test: `tests/integration/test_driver.py`

**Interfaces:**
- Consumes: `Workbench.quiesce`, `WorkbenchUnavailable`.

- [ ] **Step 1: Implement.** Call `self._workbench.quiesce()` (a) right after every agent call returns or fails, before `_check_step`, and (b) right before each gate. `WorkbenchUnavailable` raised by `quiesce`, a gate, or `execute` → outcome `STEP_FAILED` with reason `workbench unavailable: <message>` (changes discarded as for any step failure). This also settles the deferred minor "a workbench exception crashes the run".
- [ ] **Step 2: Write tests:** `test_quiesce_after_agent_and_before_gate` (FakeWorkbench event order: `quiesce` after the call, `quiesce` before `clear`/`execute`), `test_dead_workbench_is_step_failure` (fake raises `WorkbenchUnavailable` on execute; item blocks after 3 attempts with that reason), `test_quiesce_failure_is_step_failure`.
- [ ] **Step 3: Verify:** `uv run pytest -q` → pass.

---

### Task 7: Role prompts

**Files:**
- Modify: `prompts/coder.md`, `prompts/reviewer.md`, `prompts/qa.md`
- Test: `tests/unit/context_builder/test_prompt_content.py`

**Interfaces:**
- Consumes: the placeholders defined in Plan 2 Task 6 (unchanged).

- [ ] **Step 1: Write the prompts.** Each: who the agent is and that no human is available; the item, scenarios, round, and prior findings; how to run commands (`docker exec <workbench> sh -c '…'`, where `$DATABASE_URL`/`$REDIS_URL` are already set inside the workbench); what not to touch; the exact status line grammar as the first line; a "## Decisions" section. Role specifics:
  - **Coder:** implement the item to the plan and ADRs (read `docs/architecture/`, `docs/product/`); keep a `.gitignore` for build output, dependencies, and test artifacts; write unit tests after the code and make `unit_tests` write JUnit XML to `$ABA_REPORT_PATH`; on rounds > 1, address every prior finding and say how; never edit `tests/acceptance/`; `STATUS: NEEDS_HUMAN` only for credentials, paid services, or a conflict that needs the plan changed.
  - **Reviewer:** adapted from the `claude` repo's `diff-reviewer`, copied in, not linked: read the whole diff at `$review_diff_path` first; read outward from each change; try to disprove each suspicion before reporting; tiers WILL BREAK / WILL COST / WILL ROT / NIT with required evidence; check the change against the plan, ADRs, and the user's rules; check QA's tests from earlier rounds against their scenario text; verdict follows mechanically (any WILL BREAK → `DO NOT SHIP`; else any WILL COST or WILL ROT → `SHIP WITH FIXES`; else `SHIP`). Read-only: no commands.
  - **QA:** write acceptance tests only in `$acceptance_directory`, each test's name containing its scenario id in brackets; for web apps use Playwright with `@playwright/test` pinned to `$$ABA_PLAYWRIGHT_VERSION` and the runner config inside `tests/acceptance/`; the acceptance command must start and stop the app itself and write JUnit XML to `$$ABA_REPORT_PATH`; run the suite in the workbench; `QA: FAIL` with the failing scenarios and what was observed when the app doesn't meet a scenario; never edit app code.
- [ ] **Step 2: Write tests:** `test_every_prompt_uses_every_placeholder`, `test_status_line_grammar_present` (each prompt contains its exact status lines), `test_reviewer_has_tiers_and_mechanical_verdict`, `test_qa_mentions_scenario_tags_folder_and_report_path`, `test_literal_dollar_signs_escaped` (rendered prompts contain `$ABA_REPORT_PATH` and `$DATABASE_URL` literally).
- [ ] **Step 3: Verify:** `uv run pytest tests/unit/context_builder -v` → pass.

---

### Task 8: Composition root and first end-to-end run

**Files:**
- Create: `aba/composition.py`
- Create: `tests/fixtures/plans/word_count/` (a tiny Python CLI plan: one item, two scenarios, `toolchains: [python@3.12]`, no services; `unit_tests: uv run pytest tests/unit --junitxml=$ABA_REPORT_PATH`, `acceptance_tests: uv run pytest tests/acceptance --junitxml=$ABA_REPORT_PATH`)
- Test: `tests/unit/test_composition.py`, `tests/end_to_end/test_word_count.py` (marker `end_to_end`), `tests/end_to_end/__init__.py`

**Interfaces:**
- Produces: `run_plan(repo_root: Path, docker: DockerClient | None = None, runner: ClaudeRunner | None = None, clock=datetime.now) -> RunOutcome` — defaults to `CliDockerClient`, `CliClaudeRunner`, `ControlDirectory(default_control_root(repo_root), repo_root)`, `Path.home() / ".claude" / "CLAUDE.md"`; loads and checks the approved plan before Docker is touched; runs the `Driver` inside a `WorkbenchSession`.

- [ ] **Step 1: Implement.** Register markers `docker` and `end_to_end` in `pyproject.toml` and skip them in `tests/conftest.py` unless their opt-in variable is `1`.
- [ ] **Step 2: Write tests.** Unit: `test_unapproved_plan_fails_before_docker` (FakeDocker records no calls), `test_run_plan_wires_session_and_driver` (FakeDocker + FakeClaudeRunner scripted for NEEDS_HUMAN → `BLOCKED`, and the session was torn down). End to end (real Claude, real Docker, the user's default model unless `ANTHROPIC_MODEL` is set): copy the fixture to a temp dir, `git init`, approve, commit, `run_plan` → `ALL_ITEMS_DONE`; the repo has `aba/state.json` with the item DONE, `tests/acceptance/<item>/` with tests tagged `[S1]` and `[S2]`, and a clean tree; `docker ps -a` shows no `aba-…` containers afterward.
- [ ] **Step 3: Verify:** `uv run pytest -q` → pass. The end-to-end test is run once, with the user's go-ahead, because it spends real usage.

---

### Task 9: Documentation and housekeeping

**Files:**
- Modify: `README.md`, `docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md`, `.gitignore`

- [ ] **Step 1: README:** status (plan 3 done); how to run the Docker-marked and end-to-end suites and what each costs; what containers, networks, volumes, and images ABA creates and how to remove them; where service credentials live.
- [ ] **Step 2: Spec:** record the base image and Playwright version policy, container and network names, credentials location, quiesce behaviour, and anything the end-to-end run taught us.
- [ ] **Step 3: `.gitignore`:** add `.DS_Store`, and remove the tracked copy with `git rm --cached .DS_Store` (the user commits).
- [ ] **Step 4: Verify:** `uv run pytest -q` → pass.
