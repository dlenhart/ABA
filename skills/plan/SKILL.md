---
name: plan
description: Plans a new app for ABA to build, with the user - product spec, architecture, work items, acceptance scenarios - and writes ABA's plan files, checked by `aba check`. Use when the user wants ABA to build an app, or types /aba:plan. Not for planning changes to an existing codebase.
argument-hint: "[app idea]"
allowed-tools: Bash(command -v aba) Bash(aba check:*) Bash(aba approve:*) Bash(aba run:*) Bash(git status:*) Bash(git rev-parse:*) Bash(git ls-files:*) Bash(git config user.name) Bash(git log:*)
---

# Plan an app for ABA

You plan the app with the user and write the files ABA builds from. When the plan is ready, the
user approves it, here or in a terminal, and `aba run` builds the app with no human involved. The
plan is all the agents get, so it has to be complete and checkable.

The user's idea, if they gave one: $ARGUMENTS

## Rules for every step

- Follow the user's `CLAUDE.md`. It outranks anything here.
- Write only planning files: `docs/product/`, `docs/architecture/`, `aba/plan.yaml`,
  `aba/workbench.Dockerfile`, the runner configuration directly in `tests/acceptance/`, and
  `.gitignore`. No app code, no tests, no project skeleton: ABA's agents write those.
- Approve the plan and start the build only when the user types the word `approve` after the
  hand-over (step 6). Nothing else counts: not "yes", "ok", or "looks good", which are easy to give
  in passing. Never commit yourself: `aba approve --commit` does it.
- Ask one question at a time, in plain language. Mark every assumption you make as an assumption.

## Before starting

1. Run `command -v aba` and `aba check --help`. If either fails, ABA's command isn't installed, or
   is too old to have `aba check`. Tell the user to run this in a terminal, then start
   `/aba:plan` again, and stop:

   ```
   uv tool install --reinstall "${CLAUDE_PLUGIN_ROOT}"
   ```

   It needs uv (`brew install uv`). Building also needs Docker Desktop with Compose 2.24 or newer.
2. ABA builds new apps only, each in its own git repo. Run `git rev-parse --show-toplevel`, then
   `git ls-files` and `git ls-files --others --exclude-standard` (committed and new files). Continue
   only if the current folder is the top of a git repo and every file listed is a planning file
   (the paths under "Rules for every step"), or there are none. Otherwise say so and suggest
   `mkdir <app> && cd <app> && git init`, then stop.

## Step 1: The product

Interview the user. If `superpowers:brainstorming` is installed, its one-question-at-a-time style
fits, but write the result here, not where that skill saves its designs. Settle:

- what the app is for, and who uses it
- its kind: `web` (people use it in a browser), `api` (programs call it over HTTP), or `cli`
  (a command in a terminal)
- its screens, endpoints, or commands, and the key flows through them
- the data it keeps, and what must survive a restart
- UI direction: a named look, or "a well-established component library" (agents follow what is
  named and otherwise don't invent a style)
- non-goals: what this version will not do

Write `docs/product/spec.md` with those headings. Show the user a short summary and ask whether
anything is missing before moving on.

## Step 2: The architecture

Read [architecture.md](architecture.md) and follow it. It stops for the user's choice of
architecture and their read of the result, then returns here. It writes
`docs/architecture/overview.md` and any ADRs.

## Step 3: Work items and scenarios

Break the app into items that ABA's agents build one at a time. Each item gets up to 3 rounds of
coder, reviewer, and QA, so it must be small enough to finish in that.

- **One user-visible capability per item**, with 1 to 3 scenarios. Order them with `depends_on`.
- **The first item also sets up the project**: the skeleton, the app's `Dockerfile` (ending with a
  non-root `USER`), and a `docker-compose.yml` whose app service is named as in `package`. For `web`
  and `api` apps it adds `@playwright/test` as a dev dependency; the agents pin its version to the
  workbench's. Its description says: "The final pass tests the packaging with Docker; QA doesn't,
  so this item's scenarios cover only the feature." Without that sentence QA flags the packaging as
  untested.
- **Scenarios** are concrete: steps a user takes and an expected result anyone can observe. Each one
  must be testable without Docker (QA has none), and belongs to exactly one item.
- **Ids**: items `I1`, `I2`, …; scenarios `S1`, `S2`, … across the whole plan. Ids start with a
  letter (letters, digits, `-`, `_`), and `final` is reserved.

Show the user the items and their scenarios as a table, and adjust until they agree.

## Step 4: ABA's files

### `aba/plan.yaml`

```yaml
schema_version: 1
app_kind: web                      # web | api | cli
services:                          # optional; ABA starts them and sets DATABASE_URL / REDIS_URL
  - {name: postgres, version: "16"}
package: {service: web, port: 3000}   # web/api only: the docker-compose.yml service and its port
run:                               # all run in the workbench, from the repo root
  install: npm ci
  build: npm run build
  start: npm start
  stop: npm run stop
  unit_tests: npx vitest run --reporter=junit --outputFile=$ABA_REPORT_PATH
  acceptance_tests: npx playwright test -c tests/acceptance
items:
  - id: I1
    title: Add recipes
    description: A user can add a recipe with a title and ingredients. Sets up the project, the Dockerfile, and docker-compose.yml. The final pass tests the packaging with Docker; QA doesn't, so this item's scenarios cover only the feature.
    acceptance: [S1]
  - id: I2
    title: Recipes persist
    description: Recipes survive a restart.
    depends_on: [I1]
    acceptance: [S2]
scenarios:
  - id: S1
    description: Adding a recipe shows it in the list
    steps: [Open the app, Add a recipe titled Soup]
    expected: Soup appears in the list
  - id: S2
    description: Recipes survive a restart
    steps: [Add a recipe titled Soup, Restart the app]
    expected: Soup is still in the list
```

The run commands:

- All six are required, and run in the workbench from the repo root.
- `web` and `api`: `start` runs the app in the foreground until stopped, and `stop` ends it. `cli`:
  both are `"true"`.
- `unit_tests` writes JUnit XML to `$ABA_REPORT_PATH`.
- `acceptance_tests` is the command that goes with the runner template below.
- `services`: `postgres` and `redis` only. `package` is required for `web` and `api`.

### `.gitignore`

Write a `.gitignore` with at least `.claude/settings.local.json` and `.DS_Store`, so files from
this session don't end up in the app's repo or stop `aba approve --commit`.

### The workbench

Every command runs in ABA's workbench container. Its base image has Node, Playwright's browsers,
Python 3, git, build tools, and the Postgres and Redis clients. If the stack needs more (a language
runtime, uv, a system library), write `aba/workbench.Dockerfile`. It extends the base, so it has no
`FROM`. It may use only `RUN`, `COPY --from=<image>`, `ADD`, `ARG`, `ENV`, `WORKDIR`, and `LABEL`,
and may not set `ABA_*`, `PLAYWRIGHT_BROWSERS_PATH`, `PYTEST_ADDOPTS`, or `NODE_OPTIONS`. Example,
for a Python app using uv:

```dockerfile
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv
RUN uv python install 3.12
```

### The acceptance runner

Copy one template into `tests/acceptance/` and fill in every placeholder. Agents can't change this
file, so it fixes how acceptance tests start the app and report.

| App kind | Template | Placeholders | `acceptance_tests` |
|---|---|---|---|
| `web`, `api` | [templates/playwright.config.ts](templates/playwright.config.ts) | `{{APP_PORT}}`: the port `start` listens on. `{{START_COMMAND}}`: the plan's `start` command, inside a single-quoted JavaScript string, so write any `'` in it as `\'` | `npx playwright test -c tests/acceptance` |
| `cli` | [templates/conftest.py](templates/conftest.py) | `{{CLI_COMMAND}}`: how to run the app from any folder, with `{repo}` for the repo root. Prefer the installed program itself (e.g. `/opt/venv/bin/wordcount` when `install` runs `uv sync` with `UV_PROJECT_ENVIRONMENT=/opt/venv`) over a launcher like `uv run` or `npx`, which can print to stderr and break scenarios that check output exactly | the pytest the plan installs, e.g. `uv run pytest tests/acceptance -p no:cacheprovider --import-mode=importlib --junitxml=$ABA_REPORT_PATH` |

Playwright tests an `api` app through its `request` fixture, without a browser. A `cli` app's
acceptance tests run on pytest whatever the app's language, so the plan must provide it: as a dev
dependency of a Python app (the first item adds it), or for any other language from `install`
(for example `python3 -m venv .acceptance-venv && .acceptance-venv/bin/pip install -q pytest`, then
`.acceptance-venv/bin/pytest …` as the command). QA can't add it. `--import-mode=importlib` lets
two items' folders hold test files with the same name. Another runner isn't supported yet: if the
user wants one, say so and stop.

## Step 5: Check

Run `aba check .` and fix every finding it reports, then run it again, until it says the plan
passes every check. Then change the ADRs' status from Proposed to Accepted.

## Step 6: Hand over

Summarize for the user: the stack, the items in order with their scenarios, and the riskiest
assumption in the plan. Then end with exactly this choice, and nothing else to run:

> **Type `approve` to approve this plan and start the build here** (or `approve sonnet` to build
> with a specific model). Or, in a terminal:
> `aba approve . --commit`, then `aba run .` (best for a long build you want to leave running
> after closing this session).

Wait for their answer. If they ask for changes, make them, run `aba check .` again, and offer the
same choice. If their reply doesn't start with the word `approve`, don't treat it as approval.

## Step 7: Approve and build (only after the user types `approve`)

1. Run `git config user.name` (fall back to the user's login name if it's empty), then
   `aba approve . --yes --commit --by "<name>"`. ABA stamps the approval and commits the planning
   files in one commit. If it refuses because other files are uncommitted, show which, and ask the
   user whether to remove them or add them to `.gitignore`; then run it again.
2. Start `aba run .` (`ANTHROPIC_MODEL=<model> aba run .` if they named a model after `approve`) as a background command (the Bash tool's `run_in_background`), so this session
   stays free and you are told when it ends. Tell the user the build has started, that it runs
   unattended, and that `git log --oneline` shows each step. Don't poll it; if the user asks how it
   is going, read `git log --oneline -10` and `aba/state.json`. If this session closes, the build
   stops, and nothing is lost: running `aba run .` again resumes it.
3. When it ends, read its exit code and the last lines of its output, then:

   | Exit | Meaning | What you do |
   |---|---|---|
   | 0 | Every scenario passes | Summarize `aba/REPORT.md`, and give `aba start .` to run the app |
   | 2 | An item is blocked | Summarize `aba/BLOCKED.md` and help the user decide: fix code, change the plan (then `aba check`, and `approve` again), or write guidance in `BLOCKED.md`. Then `aba unblock . <item>`, and start `aba run .` in the background again |
   | 3 | Claude usage limit | Say so; when the user says to continue, start `aba run .` in the background again |
   | 4 | Docker unreachable | Ask the user to start Docker Desktop, then start `aba run .` in the background again |
   | 1 | A refusal | Show its one-line message and do what it says, with the user |
