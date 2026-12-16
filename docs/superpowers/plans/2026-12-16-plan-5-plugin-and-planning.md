# ABA Plan 5: The Plugin and `/aba:plan` — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (the user chose Native: build inline, then one fresh review on Opus). Steps use checkbox (`- [ ]`) syntax for tracking. The user's rules override the skill's defaults: **tests after implementation, never TDD; never commit** (the user commits).

**Goal:** Make this repo a Claude Code plugin whose `/aba:plan` skill plans an app with the user and writes every file ABA needs, checked by a new `aba check` command, so the user's next steps are commit, `aba approve`, `aba run`.

**Architecture:** The repo stays the Python package and becomes a plugin beside it: `.claude-plugin/` (manifest, and a marketplace listing itself) and `skills/plan/`. The skill is prose plus templates; everything it produces is checked by `aba check`, a read-only command whose rules live in `verify.py` (stage 5, next to `check_compose_config`) and reuse the plan model (`load_plan`) and the workbench rules (`check_app_dockerfile`), so the skill and `aba run` can't disagree. `plan-architecture` is copied in as a reference file the skill reads, not as a second skill.

**Tech Stack:** Python 3.12, uv, pytest; Claude Code plugins (`.claude-plugin/plugin.json`, `marketplace.json`, `skills/<name>/SKILL.md`, `${CLAUDE_PLUGIN_ROOT}`); Playwright Test (TypeScript config) and pytest as acceptance runners.

**Spec:** `docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md` §1 (planning), §2 (the plan format), "Required of Plan 5" (§4); `docs/superpowers/HANDOFF.md` "Decided 2026-12-16"; README "Building an app, step by step" §3 (the contract).

Plan 5, work list item 1. Out of scope: `/aba:unblock` (item 2), `scripts/install.sh` (item 3), security fixes (item 4), license and release (item 5).

## Decided with the user (2026-12-16, before this plan)

1. ABA is open-sourced as a Claude Code plugin; the planning skill ships here, not in the `claude` repo.
2. `plan-architecture` is copied in so the plugin is self-contained; ABA's copy may diverge.
3. The skill never approves, commits, or starts a build. The user's one gate is `aba approve`.
4. The plan is checked by a new `aba check`, using the same loader as `aba run`.
5. The skills tell the user how to install the Python side when `aba` is missing.

## Calls made in this plan (check these)

- **The architecture method is a file inside the skill, not a second skill.** `skills/plan/architecture.md`, read by `/aba:plan` at its architecture step. As a separate plugin skill (`aba:plan-architecture`) its description would compete with your personal `plan-architecture` for every "plan the architecture" request, and hiding it from Claude (`disable-model-invocation`) would also stop `/aba:plan` from using it. A file avoids both.
- **One user-facing skill, `/aba:plan`.** Product interview, architecture, items and scenarios, and the ABA files are one flow with three stops: the interview's questions, the architecture choice, and the final summary. No extra approve gates inside it.
- **Two runner templates by app kind:** Playwright Test for `web` and `api` (its `request` fixture tests an API without a browser, and the workbench already has Playwright), pytest for `cli` (tests call the command as a subprocess, so any CLI language works). The planner fills `{{…}}` placeholders. Stacks that want another runner are out of scope for v1; the skill says so.
- **No Playwright version in the skill.** The coder and QA prompts already pin `@playwright/test` to `$ABA_PLAYWRIGHT_VERSION`, so the skill only says agents handle the pin. Nothing to drift.
- **`aba check` reports every problem at once**, not the first. A broken `plan.yaml` is one finding; the file checks still run. Exit 0 when clean, 1 with findings. It takes no lock and needs no Docker or Claude.
- **`aba check` also states the approval status** (not approved yet / approved and unchanged / changed since approval) so the skill can tell the user the next command.
- **Missing `aba`:** the skill tells the user to run `uv tool install ${CLAUDE_PLUGIN_ROOT}` (the plugin's own copy, so no repo URL is needed yet). Item 3 replaces this with `scripts/install.sh`. If `aba check` is unknown (an older install), the same message.
- **A `CLAUDE.md` for this repo is created now** (how the repo is worked on, the test commands, the plugin layout). Item 3 adds the install script to it.
- **Plugin version equals `pyproject.toml`'s** (`0.1.0`), enforced by a test, so the skills and the `aba` they call are released together.
- **No `author` or `repository` in the manifest yet:** item 5 settles the public identity and URL.

## Global Constraints

- Plugin name `aba`; marketplace name `aba`; install is `/plugin install aba@aba`. Skill folder `skills/plan/` → `/aba:plan`.
- Manifest at `.claude-plugin/plugin.json`, marketplace at `.claude-plugin/marketplace.json` with `"source": "./"`.
- In skill text, refer to plugin files as `${CLAUDE_PLUGIN_ROOT}/...` or `${CLAUDE_SKILL_DIR}/...` (substituted when the skill loads; not in the Bash environment).
- Plan contract, verbatim from the README: test commands write JUnit XML to `$ABA_REPORT_PATH`; acceptance tests live in `tests/acceptance/<item id>/` with `[S1]`-style ids in test names; the acceptance command starts and stops the app itself and, when `ABA_APP_URL` is set, tests that URL and starts nothing; every app ships a `Dockerfile` ending with a non-root `USER` and a `docker-compose.yml`; packaging goes in an item whose scenarios need no Docker; ids start with a letter, `final` is reserved, every scenario belongs to exactly one item.
- `aba/workbench.Dockerfile`: no `FROM`; only `RUN`, `COPY --from=…`, `ADD`, `ARG`, `ENV`, `WORKDIR`, `LABEL`.
- Workbench base image provides Node, Playwright's browsers, Python 3, git, build tools, Postgres/Redis clients. Services: `postgres`, `redis` only.
- Keep the file count down; harness vocabulary; plain language in user-facing text.

## Review Focus

1. **A run directory that isn't a fresh repo** (no `git init`, or an existing codebase): the skill must stop and say ABA builds new apps only; `aba check` reports a missing `.git`.
2. **The user's personal `plan-architecture` is also installed:** `/aba:plan` must use its own `architecture.md`, and its description must not claim general architecture requests.
3. **A plan whose runner config ignores `ABA_APP_URL`:** the final pass would test a second app the config started, not the packaged one. `aba check` flags it for `web`/`api`.
4. **Templates with an unfilled `{{…}}` placeholder:** `aba check` flags any `{{` left in a runner config file.
5. **`aba` missing or too old** when `/aba:plan` starts: the skill must say exactly what to run before planning, not fail at the end.

Each has a test in its owning task (1, 3, 4 in Task 1; 2 and 5 are skill prose, verified manually in Task 3).

---

### Task 1: `aba check`

**Files:**
- Modify: `aba/verify.py` (new section after the compose checks, `# --- plan check ---`)
- Modify: `aba/cli.py` (new `check` subcommand and `_check`)
- Test: `tests/test_verify.py`, `tests/test_cli.py`

**Interfaces:**
- Produces: `check_plan_files(repo_root: Path) -> list[str]` in `aba/verify.py` (each string one plain-language finding, prefixed with the repo-relative file it's about); `describe_approval(repo_root: Path) -> str` in `aba/verify.py`; `aba check <repo>` (exit `0` clean, `1` with findings).
- Consumes: `load_plan`, `PlanInvalid`, `compute_plan_hash`, `PLAN_FILE`, `WORKBENCH_DOCKERFILE` (`aba/plan.py`); `check_app_dockerfile`, `WorkbenchDockerfileInvalid` (`aba/runtime.py`); `ACCEPTANCE_TEST_DIRECTORY` (`aba/policy_gate.py`).

- [ ] **Step 1: Implement `check_plan_files(repo_root: Path) -> list[str]`**

Findings, in this order, with this wording (`<…>` filled in):

| Rule | Finding |
|---|---|
| `.git` missing | `<repo> is not a git repository: run git init (ABA builds new apps in their own repo)` |
| `load_plan` raises `PlanInvalid` | `aba/plan.yaml: <message>` (then skip every rule that needs the plan) |
| `check_app_dockerfile` raises (file present) | `<message>` |
| `docs/product/spec.md` missing or blank | `docs/product/spec.md is missing or empty` |
| `docs/architecture/overview.md` missing or blank | `docs/architecture/overview.md is missing or empty` |
| no file directly under `tests/acceptance/` | `tests/acceptance/ has no runner configuration (playwright.config.ts or conftest.py)` |
| a runner config file contains `{{` | `tests/acceptance/<name> still has an unfilled {{placeholder}}` |
| `run.unit_tests` lacks `ABA_REPORT_PATH` | `aba/plan.yaml: run.unit_tests must write JUnit XML to $ABA_REPORT_PATH` |
| neither `run.acceptance_tests` nor any runner config mentions `ABA_REPORT_PATH` | `aba/plan.yaml: run.acceptance_tests must write JUnit XML to $ABA_REPORT_PATH` |
| `run.acceptance_tests` lacks `tests/acceptance` | `aba/plan.yaml: run.acceptance_tests must run the tests under tests/acceptance/` |
| `web`/`api` and no runner config mentions `ABA_APP_URL` | `tests/acceptance/: the runner configuration must test ABA_APP_URL when it is set, and then start no app` |

"Runner config files" are regular files directly in `tests/acceptance/` (not subfolders, not symlinks). Text checks are substring checks; they catch omissions, not intent.

- [ ] **Step 2: Implement `describe_approval(repo_root: Path) -> str`** (only called when the plan loads)

Returns `Not approved yet.`, `Approved by <by> at <at>, unchanged since.`, or `Changed since <by> approved it at <at>; approve it again.`

- [ ] **Step 3: Add `aba check <repo>` to `aba/cli.py`**

Subcommand help: `check the plan files before approving (read-only)`. `_check(repo: Path) -> int`: with findings, print `aba check: <n> problem(s) in <repo>:` then `  - <finding>` per line, to stderr, exit `EXIT_ERROR`. Clean: print `The plan passes every check. <describe_approval>` then, when not approved or changed, `Next: commit, then \`aba approve <repo>\`.`; exit `EXIT_DONE`. No `RunLock`, no `ControlDirectory`: it only reads files.

- [ ] **Step 4: Write tests in `tests/test_verify.py`**

A helper `_checkable_repo(tmp_path) -> Path`: `copy_valid_plan_repo`, change `run.acceptance_tests` to `npx playwright test -c tests/acceptance`, and write `tests/acceptance/playwright.config.ts` containing `ABA_APP_URL` and `ABA_REPORT_PATH`. Tests:

- `test_check_passes_a_complete_plan`: `check_plan_files(repo) == []`.
- `test_check_reports_every_problem_at_once`: remove the spec and the runner config and break `unit_tests`; assert all three findings present.
- `test_check_reports_an_invalid_plan_and_still_checks_files`: an item naming an unknown scenario, and no spec → both findings.
- `test_check_requires_a_git_repository`: `copy_valid_plan_repo(..., with_git=False)` → the `git init` finding.
- `test_check_refuses_a_workbench_dockerfile_with_from`: `aba/workbench.Dockerfile` = `FROM alpine` → a finding naming `FROM`.
- `test_check_flags_unfilled_placeholders`: config contains `{{START_COMMAND}}` → placeholder finding.
- `test_check_requires_app_url_for_web_but_not_cli`: config without `ABA_APP_URL` → finding for `web`; with `app_kind: cli` (and `package` removed) → no such finding.
- `test_check_accepts_report_path_in_the_runner_config`: `acceptance_tests` without `ABA_REPORT_PATH`, config with it → no report-path finding.
- `test_describe_approval_states`: not approved; approved (via `approve_plan`); changed after approval.

- [ ] **Step 5: Write tests in `tests/test_cli.py`**

- `test_check_exit_codes_and_output`: a complete repo → exit 0, stdout contains `passes every check` and `aba approve`; a broken one → exit 1, stderr lists each finding.

- [ ] **Step 6: Run** `uv run pytest tests/test_verify.py tests/test_cli.py -q` — expect all pass; then `uv run pytest -q` — expect the whole suite green.

---

### Task 2: The plugin, the runner templates, the architecture reference

**Files:**
- Create: `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`
- Create: `skills/plan/architecture.md` (from `~/Desktop/current_programs/claude/skills/plan-architecture/SKILL.md`)
- Create: `skills/plan/templates/adr-template.md` (copied unchanged from the same skill)
- Create: `skills/plan/templates/playwright.config.ts`, `skills/plan/templates/conftest.py`
- Test: `tests/test_plugin.py` (new: the plugin is a new deliverable with no module to mirror)

**Interfaces:**
- Produces: template placeholders `{{START_COMMAND}}`, `{{APP_PORT}}` (Playwright) and `{{CLI_COMMAND}}` (pytest); the `run_cli` fixture; `architecture.md`'s output paths `docs/architecture/overview.md` and `docs/architecture/decisions/NNNN-short-title.md`.

- [ ] **Step 1: Write the manifests**

`plugin.json`: `name: "aba"`, `version: "0.1.0"`, `description` (one sentence: plan an app with Claude, approve it, and ABA builds it with Claude Code agents), `license: "MIT"`, `keywords`. `marketplace.json`: `name: "aba"`, `owner: {name: "ABA"}` (placeholder until item 5), `plugins: [{name: "aba", source: "./", description: <same>}]`.

- [ ] **Step 2: Write `skills/plan/templates/playwright.config.ts`**

A header comment: written at planning, read-only to agents, and why each setting exists. Settings: `testDir: '.'`; `outputDir: '/tmp/aba-playwright'` (the folder is read-only in the workbench); `reporter: [['junit', { outputFile: process.env.ABA_REPORT_PATH }]]`; `use.baseURL`: `ABA_APP_URL` when set, else `http://127.0.0.1:{{APP_PORT}}`; `webServer: appUrl ? undefined : { … }` (with `const appUrl = process.env.ABA_APP_URL`): `command: '{{START_COMMAND}}'`, `url` the local URL, `cwd: process.cwd()` (run commands start at the repo root), `reuseExistingServer: false`, `timeout: 120_000`. The matching plan command is `npx playwright test -c tests/acceptance`.

- [ ] **Step 3: Write `skills/plan/templates/conftest.py`**

Docstring: written at planning, read-only to agents; tests call the app through `run_cli`. `COMMAND = "{{CLI_COMMAND}}"`, where `{repo}` stands for the repo root (e.g. `uv run --project {repo} wordcount`). Fixture `run_cli(tmp_path)` returning `run(*arguments: str, input: str | None = None, timeout: float = 60) -> subprocess.CompletedProcess[str]`: runs `shlex.split(COMMAND.format(repo=REPO_ROOT)) + list(arguments)` in `tmp_path`, text mode, output captured, never raising on a nonzero exit. The matching plan command is `<pytest> tests/acceptance -p no:cacheprovider --junitxml=$ABA_REPORT_PATH`.

- [ ] **Step 4: Write `skills/plan/architecture.md`**

Copy `plan-architecture/SKILL.md`, then change only these:
- Drop the frontmatter; title `# Architecture method (step 2 of /aba:plan)`.
- Replace "Working with other skills" with: the product spec at `docs/product/spec.md` is settled and is the requirements; read it, don't re-ask; this file's steps 3–8 are the architecture; hand back to `/aba:plan` after step 9.
- Step 1: drop "In an existing project…" (ABA builds new apps only); the scenarios in step 1 are quality scenarios, distinct from the acceptance scenarios `/aba:plan` writes later.
- "Choose the size": default to Compact for a first version; say why if proposing Full.
- Step 4: add that the stack must run in ABA's workbench (base contents and the `workbench.Dockerfile` rules, by reference to `/aba:plan`'s constraints section) and that services are Postgres and Redis only.
- Step 7: acceptance tests are QA's, under `tests/acceptance/`; plan seams for unit tests; nothing is verified by hand during a build (agents run unattended), so the "by hand" list is for after `aba run` finishes.
- Step 8: fixed paths `docs/architecture/overview.md`, `docs/architecture/decisions/`; ADR template link `templates/adr-template.md`.
- Step 9: replace with "Stop for the user's choice of architecture (step 3) and their read of the overview, then return to `/aba:plan` step 3." Drop "mark the ADRs as accepted" here; `/aba:plan` marks them when it finishes.

- [ ] **Step 5: Write `tests/test_plugin.py`**

- `test_manifests_agree`: both JSON files parse; `plugin.json` `name == "aba"`; its `version` equals `pyproject.toml`'s `[project].version`; the marketplace lists exactly one plugin, named `aba`, `source == "./"`.
- `test_every_placeholder_is_documented_in_the_skill`: every `{{NAME}}` in `skills/plan/templates/*` appears in `skills/plan/SKILL.md`. (Fails until Task 3; run it after Task 3.)
- `test_playwright_template_honors_the_contract`: the text contains `ABA_APP_URL`, `ABA_REPORT_PATH`, `/tmp/`, and `webServer: appUrl ? undefined :`.
- `test_conftest_template_runs_a_command_and_reports`: copy the template into `tmp_path/tests/acceptance/conftest.py` with `{{CLI_COMMAND}}` → `python3 -c "import sys; print(len(sys.argv) - 1)"`, add `tests/acceptance/I1/test_count.py` asserting `run_cli("a", "b").stdout.strip() == "2"` in a test named `test_counts[S1]`-style (parametrized with `"S1"`), run `sys.executable -m pytest tests/acceptance -p no:cacheprovider --junitxml=<tmp>/report.xml` from `tmp_path` in a subprocess; assert exit 0 and that `aba.verify.parse_junit(report)` has one passing case whose name contains `S1`.
- `test_checked_plan_with_the_templates_passes_aba_check`: build a repo from `copy_valid_plan_repo`, drop in the filled Playwright template and `acceptance_tests: npx playwright test -c tests/acceptance` → `check_plan_files == []` (ties Task 1 to Task 2).

- [ ] **Step 6: Run** `uv run pytest tests/test_plugin.py -q` (placeholder test excepted until Task 3) and `claude plugin validate .` — expect no errors. (`validate` is local and spends no usage.)

---

### Task 3: The `/aba:plan` skill

**Files:**
- Create: `skills/plan/SKILL.md`

**Interfaces:**
- Consumes: `aba check <repo>` (Task 1); `${CLAUDE_SKILL_DIR}/architecture.md`, `${CLAUDE_SKILL_DIR}/templates/*` (Task 2).

- [ ] **Step 1: Frontmatter**

`name: plan`; `description`: plans a new app for ABA to build: product spec, architecture, work items, acceptance scenarios, and ABA's plan files. Use when the user wants ABA to build an app, or types /aba:plan. Not for planning work on an existing codebase. `argument-hint: "[app idea]"`; `allowed-tools: Bash(aba check:*) Bash(command -v aba) Bash(git status:*)`.

- [ ] **Step 2: Body sections, in this order** (thin; rules that apply to every step at the top)

1. **Rules.** Follow the user's `CLAUDE.md`. Write only planning files (list them). Never approve, commit, or run `aba run`. Plain language with the user.
2. **Before starting.** `command -v aba`, then `aba check --help`; if either fails, tell the user to run `uv tool install ${CLAUDE_PLUGIN_ROOT}` (or `uv tool install --reinstall …` for an old one) and stop. The current folder must be the new app's git repo with nothing but planning files; otherwise say ABA builds new apps only, suggest `mkdir <app> && cd <app> && git init`, and stop.
3. **Step 1, product.** Interview one question at a time (use `superpowers:brainstorming`'s interview style if installed, but write here): purpose, users, `app_kind` (`web`/`api`/`cli`), screens or endpoints or commands, key flows, UI direction (named look, or "a well-established component library"), non-goals, data that must persist. Write `docs/product/spec.md` with those headings. Confirm it with the user in one message.
4. **Step 2, architecture.** Read and follow `${CLAUDE_SKILL_DIR}/architecture.md`. Stops for the user's choice.
5. **Step 3, items and scenarios.** Rules: one user-visible capability per item, 1–3 scenarios each, ordered by `depends_on`; the first item also creates the project skeleton, the app's `Dockerfile` (ending with a non-root `USER`) and `docker-compose.yml` (service name = `package.service`), and for `web`/`api` adds `@playwright/test` as a dev dependency (agents pin its version); its description says the final pass tests packaging and QA doesn't. Scenarios: concrete steps and an observable expected result, testable without Docker, phrased as a user would act; ids `I1…`, `S1…`.
6. **Step 4, ABA files.** `aba/plan.yaml` (the README's shape, inline here as the reference), with run-command rules: run from the repo root in the workbench; `start` runs in the foreground until stopped and `stop` ends it (`web`/`api`), both `true` for `cli`; test commands write JUnit XML to `$ABA_REPORT_PATH`; `package` for `web`/`api`. `aba/workbench.Dockerfile` only for tools beyond the base (list the base contents and the allowed instructions). The runner config: copy `${CLAUDE_SKILL_DIR}/templates/playwright.config.ts` (`web`, `api`) or `templates/conftest.py` (`cli`) into `tests/acceptance/`, filling every placeholder — document `{{START_COMMAND}}`, `{{APP_PORT}}`, `{{CLI_COMMAND}}` here — and set `acceptance_tests` to the matching command. Write no tests and no app code.
7. **Step 5, check.** Run `aba check .`; fix every finding and re-run until it passes. Mark the ADRs accepted.
8. **Step 6, hand over.** Summarize: items in order with their scenarios, the stack, the riskiest assumption, and then the commands: `git add -A && git commit -m "plan"`, `aba approve .`, `git commit -am "approve plan"`, `aba run .`. Say that `aba run` runs unattended for a long time and should be started in a terminal, not from this session.

- [ ] **Step 3: Run** `uv run pytest tests/test_plugin.py -q` (all, including the placeholder test) and `claude plugin validate .` — expect pass.

---

### Task 4: README, CLAUDE.md, handoff

**Files:**
- Modify: `README.md`, `docs/superpowers/HANDOFF.md`
- Create: `CLAUDE.md`

- [ ] **Step 1: README.** §1 setup adds the plugin: from the ABA folder, `/plugin marketplace add ./` then `/plugin install aba@aba` (and `claude --plugin-dir <path>` for working on ABA). §3 becomes "Plan it with `/aba:plan`" (what it asks, what it writes, that it ends at `aba check`), keeping the hand-written route and the rules list below it as the contract; the `acceptance_tests` example matches the template's command. Commands section and exit-code text gain `aba check`. A short "Plugin layout" line under the repo layout.
- [ ] **Step 2: `CLAUDE.md`.** How this repo is worked on (the "How this user works" list from the handoff, generalized for contributors: plan first, tests after implementation, one module per harness stage, keep the file count down, harness vocabulary), the test commands (and which spend Claude usage), the plugin layout and that skills reference files via `${CLAUDE_PLUGIN_ROOT}` / `${CLAUDE_SKILL_DIR}`, and that `README.md` is updated with every change.
- [ ] **Step 3: HANDOFF.** Plan 5 row → Done; work list item 1 → done; record the calls above that the user confirmed.
- [ ] **Step 4: Run** `uv run pytest -q` — expect green.

---

## Verification by the user (manual, after the review)

1. `claude --plugin-dir "<ABA folder>"` in a new empty folder after `git init`; type `/aba:plan` and plan a tiny CLI (e.g. a word counter). Check: it asks one question at a time, stops for the architecture choice, writes the files, runs `aba check` until it passes, and ends with the four commands without running them.
2. Repeat with a tiny web app; open `tests/acceptance/playwright.config.ts` and check the placeholders are filled.
3. With your personal `plan-architecture` installed, ask "plan the architecture for X" in an unrelated folder: your skill should load, not ABA's.
4. In a folder with existing code, `/aba:plan` should stop and say ABA builds new apps only.
5. Optional, costs usage (ask first; Sonnet): commit, `aba approve .`, `aba run .` on the CLI plan from step 1.

---

## Addendum (2026-12-16, after the user's first `/aba:plan` run)

Decided with the user: approve and build from the same session, keeping the terminal route.

- `aba approve --commit`: stamps, then commits the planning files and the stamp in one commit
  (`Approve plan (by <name>)`); refuses when any non-planning file is uncommitted, before stamping.
  Planning files: `aba/plan.yaml`, `aba/workbench.Dockerfile`, `docs/product/**`,
  `docs/architecture/**`, `.gitignore`, and files directly in `tests/acceptance/`. Tests in
  `tests/test_cli.py`.
- `/aba:plan` step 6 ends with one choice (type `approve`, or the terminal's two commands); step 7,
  only after the literal word `approve`, runs `aba approve . --yes --commit --by <git user>`, starts
  `aba run .` in the background, and acts on its exit code. The skill writes a `.gitignore`.
- From the first run: the skill prefers the installed program over `uv run`/`npx` in
  `{{CLI_COMMAND}}` (a launcher's stderr breaks exact-output scenarios).
