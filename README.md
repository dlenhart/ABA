# App Builder Automation (ABA)

ABA turns an approved app plan into a working web app, API, CLI, or service. You plan the app with
Claude using the `/aba:plan` skill (ABA is also a Claude Code plugin). After you approve the
plan, a Python driver runs Claude Code agents in a code → review → QA loop until every acceptance
scenario passes. Claude runs on your Mac under your normal login. Every build, test, and run command
goes through `docker exec` into a per-app workbench container, and permission rules confine the
agents to the app's repo.

- Design: [docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md](docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md)
- Headless Claude Code findings the guardrails rely on: [docs/verification/2026-12-claude-headless-findings.md](docs/verification/2026-12-claude-headless-findings.md)

Status: under construction. Done: plan 1 (guardrails), plan 2 (orchestrator core), plan 3
(workbench, services, role prompts), plan 4 (final pass, reports, the `aba` command), plan 5 (the
plugin, `/aba:plan`, `aba check`). Next: `/aba:unblock`, an install script, security fixes, then an
open-source release (MIT, macOS only for now).

## Building an app, step by step

### 1. One-time setup

Install [uv](https://docs.astral.sh/uv/) (`brew install uv`) and Docker Desktop (with Compose 2.24 or
newer), and sign in to Claude Code. Then, from this folder:

```
uv sync
uv tool install --editable .     # puts `aba` on your PATH; `--editable` picks up changes to ABA
```

Then add the plugin, which gives Claude Code the `/aba:plan` skill. In Claude Code, from this folder:

```
/plugin marketplace add ./
/plugin install aba@aba
```

To try a change to the skills without reinstalling, start Claude with `claude --plugin-dir <this folder>`.
If `/aba:plan` finds `aba` missing or too old, it tells you the command that installs it.

### 2. Make an empty repo for the app

```
mkdir ~/code/recipes && cd ~/code/recipes && git init
```

ABA builds new apps only, and commits to this repo's current branch after every step.

### 3. Plan it with `/aba:plan`

Start Claude Code in the app's repo and type `/aba:plan` (optionally followed by your idea). It:

1. Interviews you about the product, one question at a time, and writes `docs/product/spec.md`.
2. Compares two or three architectures, stops for your choice, and writes `docs/architecture/`.
3. Breaks the app into work items with acceptance scenarios, and shows them to you.
4. Writes `aba/plan.yaml`, `aba/workbench.Dockerfile` if the stack needs one, and the acceptance
   runner's configuration in `tests/acceptance/` (from the skill's templates).
5. Runs `aba check .` and fixes what it reports until the plan passes.
6. Hands over with one choice: type `approve` to approve the plan and start the build right there,
   or use the terminal (steps 4 and 5). Only the word `approve` counts; a plain "yes" doesn't.
7. After `approve`, runs `aba approve . --commit` and starts `aba run .` in the background of the
   session, then tells you how it ended (and helps with a block). Close the session and the build
   stops; `aba run .` resumes it.

The rest of this section is the contract the skill writes to. You can also write the files by hand
and run `aba check .`: `tests/fixtures/plans/word_count/` is a complete small example (a Python
CLI), and `tests/fixtures/apps/hello_web/` shows a web app's acceptance test and packaging.

| File | What it holds |
|---|---|
| `aba/plan.yaml` | What to build and how to prove it. Schema: `schema/plan.schema.json` |
| `docs/product/spec.md` | What the app is for, its users, screens or commands, key flows, UI direction |
| `docs/architecture/overview.md` | Stack, modules, layers, patterns (ADRs alongside, optional) |
| `aba/workbench.Dockerfile` | Optional: tools the app needs beyond ABA's base image (which has Node, Playwright's browsers, Python 3, git, build tools, Postgres/Redis clients). No `FROM`; only `RUN`, `COPY --from=…`, `ADD`, `ARG`, `ENV`, `WORKDIR`, `LABEL` |
| `tests/acceptance/` config | The acceptance runner's configuration (e.g. `playwright.config.ts` or a `conftest.py`), so agents can't change how tests run |

A minimal `aba/plan.yaml`:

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
  acceptance_tests: npx playwright test -c tests/acceptance   # the config writes the JUnit report
items:                             # built in dependency order, one at a time
  - id: I1
    title: Add recipes
    description: A user can add a recipe with a title and ingredients. Sets up the project, the Dockerfile, and docker-compose.yml. The final pass tests the packaging with Docker; QA doesn't, so this item's scenarios cover only the feature.
    acceptance: [S1]
  - id: I2
    title: Recipes persist
    description: Recipes survive a restart.
    depends_on: [I1]
    acceptance: [S2]
scenarios:                         # what "done" means; QA turns each into an automated test
  - id: S1
    description: Adding a recipe shows it in the list
    steps: [Open the app, Add a recipe titled Soup]
    expected: Soup appears in the list
  - id: S2
    description: Recipes survive a restart
    steps: [Add a recipe titled Soup, Restart the app]
    expected: Soup is still in the list
```

The rules ABA enforces, so the plan has to fit them:

- **Test reports.** `unit_tests` and `acceptance_tests` must write JUnit XML to `$ABA_REPORT_PATH`.
  ABA runs them itself and reads the report; at least one test must run.
- **Acceptance tests** live in `tests/acceptance/<item id>/`, and each test's name contains its
  scenario id in brackets (`[S1] adds a recipe`). The acceptance command starts and stops the app
  itself (e.g. Playwright's `webServer`), and when `ABA_APP_URL` is set it must test that URL and
  start nothing (that's how the final pass tests the packaged app).
- **Packaging.** Every app ships a `Dockerfile` (ending with a non-root `USER`) and a
  `docker-compose.yml`; put that work in an item whose scenarios QA can test without Docker (QA has
  none; the final pass tests the packaging).
- **Web apps** pin `@playwright/test` to the version in ABA's image (`1.66.0`); the agents are told
  the version, so the plan only has to add the dependency.
- **IDs** start with a letter (letters, digits, `-`, `_`); `final` is reserved; every scenario
  belongs to exactly one item.

### 4. Approve (if you didn't type `approve` in Claude)

```
aba approve . --commit           # shows the whole plan the first time; answer y; commits it
```

Without `--commit`, `aba approve` only stamps the plan, and you commit the planning files and the
stamp yourself. `--commit` refuses if anything other than planning files is uncommitted.

Approval covers `aba/plan.yaml`, `aba/workbench.Dockerfile`, `docs/product/`, and
`docs/architecture/`. Change any of them later and `aba run` refuses until you `aba approve` again
(it shows what changed since the last approval).

### 5. Run it, and walk away

```
aba run .
```

ABA builds the workbench image (several minutes the first time), starts the services, then works
through the items: coder → reviewer → QA per item, up to 3 rounds each, committing after every
step. You get a notification and a terminal bell when it stops. `aba run .` again always resumes
where it left off (after a usage-limit stop, a crash, a closed laptop).

| It stopped with | What to do |
|---|---|
| `Done` (exit 0) | Read `aba/REPORT.md`, then step 6 |
| `Blocked` (exit 2) | Read `aba/BLOCKED.md`. Fix code and commit, edit the plan (then `aba approve .`), or write guidance under "Your guidance" in `BLOCKED.md`. Then `aba unblock . <item>` and `aba run .` |
| Usage limit (exit 3) | Run `aba run .` again once your Claude usage resets |
| Docker unreachable (exit 4) | Start Docker Desktop, `aba run .` |
| A one-line refusal (exit 1) | Do what it says (commit your changes, approve the plan, ...) |

While it runs, `git log --oneline` shows each step, `aba/rounds/<item>/` holds every review and test
result, and `aba/decisions.md` lists what the agents decided that the plan didn't.

### 6. Run the app

```
aba start .                      # checks docker-compose.yml, then docker compose up --build
```

`aba/REPORT.md` gives the URL. Plain `docker compose up --build` works too, without the check.

## Commands

```
aba check <repo>                 # check the plan files before approving (read-only)
aba approve <repo> [--commit]    # show what changed in the plan since you last approved it, and approve
aba run <repo>                   # build it (run it again to resume after any stop)
aba unblock <repo> <item>        # after a block: give the item a fresh 3 rounds
aba start <repo>                 # check docker-compose.yml, then docker compose up --build
```

`aba run` exits `0` when every scenario passes, `2` when an item is blocked, `3` when the Claude usage
limit stopped it, `4` when Docker wasn't reachable, and `1` for anything else (an unapproved plan, a
dirty tree, ...). It rings the terminal bell and shows a macOS notification whenever a run stops.

- **Check.** `aba check` lists every problem with the planning files at once: the plan itself (the
  same loader `aba run` uses), the workbench Dockerfile, the product spec and architecture
  overview, and the acceptance runner configuration (present, placeholders filled, writes JUnit to
  `$ABA_REPORT_PATH`, honors `ABA_APP_URL`). It exits `0` when the plan is ready and says whether
  it's approved, `1` with problems.
- **Approve.** `aba approve` finds the last commit whose plan matches the recorded approval, prints
  the diff since (or the whole plan the first time), asks, and re-stamps `approved:` in
  `aba/plan.yaml` without touching the rest of the file. It doesn't commit unless you pass
  `--commit`, which commits the planning files and the stamp together (and refuses when any other
  file is uncommitted).
- **Blocked.** ABA writes `aba/BLOCKED.md`: what was tried each round and why it failed, the coder's
  last account, and what's needed from you. Fix and commit, or write guidance under "Your guidance"
  (no need to commit that), then `aba unblock`. The item's round files and `BLOCKED.md` move to
  `aba/rounds/<item>/blocked-<n>/`, and every agent on that item gets your guidance. An unblocked
  `final` goes back to ABA's own check first, so a fix you committed is picked up without an agent.
- **Done.** After the last item, ABA runs the final pass (below) and writes `aba/REPORT.md`: how to
  run the app, each scenario's result in the workbench and in the packaged app, the decisions the
  agents made, scan warnings, and the run summary.

### The final pass

When every planned item is done, ABA checks the whole app itself, with no agent:

1. A fresh `git clone` in the workbench, the plan's `install` and `build`, the unit tests, and every
   acceptance scenario.
2. A smoke test: `start` keeps running for 15 s and stops with `stop` (CLI apps: both exit 0).
3. The packaged run: ABA validates `docker-compose.yml`. Web and API apps: `docker compose up` as
   its own project with host ports removed, then the acceptance suite again with
   `ABA_APP_URL=http://<package.service>:<package.port>`. CLI apps: `docker compose build` only.
4. An output scan: gitleaks (any finding fails) and Semgrep's default rules (ERROR fails; warnings go
   to the report). Suppression files and comments (`.semgrepignore`, `.gitleaksignore`, `nosemgrep`,
   `gitleaks:allow`) don't count.

If anything fails, the `final` item goes coder → reviewer → this check again, up to 3 rounds. If
you add items to a finished plan, the final pass runs again after them.

### What `docker-compose.yml` may contain

Agents write it, and it runs on your Docker, so `aba start` and the final pass accept only an
allowlist of keys, checked on what `docker compose config` resolves (includes, extends, and
`${VAR}` included). Mounts must be named volumes, tmpfs, or read-only (`:ro`) binds of paths inside
the repo (a writable bind would let the app plant git hooks that run on your Mac); build contexts
and env files must be in the repo; volumes and networks keep compose's own `<project>_<name>` names.
`aba start` runs compose with a minimal environment (your shell's variables, tokens included, don't
reach the compose file; the repo's `.env` still does) and the folder's project name. `privileged`, `cap_add`, host namespaces (`network_mode`, `pid`,
`ipc`), devices, `security_opt`, `container_name`, secrets, configs, and external networks or volumes
are refused. Plain `docker compose up` skips this check; that's your call.

## Code layout

One module per agent harness stage (see the Vocabulary section of the design):

| Module | Stage | What's in it |
|---|---|---|
| `aba/cli.py` | (edge) | The `aba` command, exit codes, notifications |
| `aba/orchestrator.py` | Orchestrator, accepted result, feedback | The driver loop, the final pass, `BLOCKED.md`/`REPORT.md`, unblock |
| `aba/plan.py` | Orchestrator | Plan model, loading, approval fingerprint and stamping |
| `aba/run_state.py` | Orchestrator | Run state, item transitions, agents' status lines |
| `aba/repository.py` | Orchestrator | Control directory, run lock, hardened git, approval history |
| `aba/context_builder.py` | 1. Context builder | Instructions file (your `CLAUDE.md` + project `CLAUDE.md` + ABA rules), role prompts from `aba/prompts/` |
| `aba/llm.py` | 2. LLM | `claude -p` adapter |
| `aba/policy_gate.py` | 3. Policy gate | Roles and permission settings |
| `aba/runtime.py` | 4. Runtime | Workbench port, read-only mounts, Docker client, image recipe, services, compose stack |
| `aba/verify.py` | 5. Verify | Integrity snapshots and guard, git config audit, step checks, JUnit parsing, verification gates, compose allowlist, output scan, final check |
| `aba/observability.py` | Observability | Call log, run summary, `BLOCKED.md` and `REPORT.md` text |

The plugin sits beside the package: `.claude-plugin/` holds `plugin.json` and a `marketplace.json`
that lists this repo itself, and `skills/plan/` is `/aba:plan` (`SKILL.md`, `architecture.md`, the
architecture method adapted from the `plan-architecture` skill, and `templates/`).

Tests mirror the modules (`tests/test_<module>.py`; the plugin's in `tests/test_plugin.py`), with shared fakes in `tests/fakes.py` and repo
helpers in `tests/helpers.py`. `aba/prompts/` holds the role prompts and `aba/workbench/` the workbench
Dockerfile, inside the package so a non-editable install carries them. `schema/plan.schema.json` is generated from the plan model: `uv run python -m aba.plan`.

## Where a run's files go

In the target app's repo (committed by ABA after every step):

- `aba/plan.yaml`: the approved plan (written by planning; ABA never edits it)
- `aba/state.json`: item statuses, rounds, and the in-progress marker used to resume
- `aba/rounds/<item>/`: each step's findings, gate results, and the reviewer's diff
- `aba/runs/<run id>/calls.jsonl` and `prompts/`: one record per agent call, and the exact prompt
  each call got. Instructions (which include your private `CLAUDE.md`) are not committed: each
  prompt file names the hash of a copy kept in the control directory under `runs/<run id>/`
- `aba/decisions.md`: decisions agents made that the plan didn't cover
- `aba/rounds/final/`: the final check's results per round
- `aba/BLOCKED.md` (when an item is blocked) and `aba/REPORT.md` (when the run is done)
- `tests/acceptance/<item>/`: acceptance tests, written by QA only

Outside the repo, in `~/.aba/control/<repo>-<hash>/`: each role's permission settings, the
instructions file, an empty git hooks directory, and `trusted-git-files.json` (what ABA last trusted
about `.git`; a run refuses to start if git's own files changed since). The run lock is
`.git/aba-run.lock`. If you resume a run that was cut off, your uncommitted changes are saved with
`git stash`, never deleted.

## Working on ABA itself

Same prerequisites as step 1 above; `uv sync` installs the pinned Python 3.12 and the test tools.

### Run the tests

```
uv run pytest                                   # unit and integration tests; opt-in suites are skipped
uv run pytest tests/test_orchestrator.py -v     # the driver end to end (fake Claude, fake workbench, real git)
ABA_RUN_DOCKER_TESTS=1 uv run pytest tests/test_runtime_docker.py -v   # real Docker, no Claude; ~5 min first time
ABA_RUN_GUARDRAIL_TESTS=1 uv run pytest tests/test_guardrails.py -v    # real Claude (haiku) + Docker
ABA_RUN_END_TO_END=1 uv run pytest tests/test_end_to_end.py -v -s      # real build of a tiny app; your default model
```

The end-to-end test builds the plan in `tests/fixtures/plans/word_count/` (a Python CLI) with real
Claude in a real workbench, through the final pass. It spends real usage: set `ANTHROPIC_MODEL` to
pick a cheaper model. The Docker suite runs the final check against `tests/fixtures/apps/hello_web/`
(a hand-written web app) without Claude.

## What ABA creates in Docker

Every name uses the repo's identity, `<slug>-<hash>`: the folder name plus 8 hex of the folder's
device and inode, so two repos that are both called `app` never share anything. For a repo:
the workbench container `aba-<id>-workbench`, service containers `aba-<id>-postgres` /
`aba-<id>-redis`, the network `aba-<id>-net` (all removed when a run ends; after a hard crash, at the
start of the next run), the volumes `aba-<id>-postgres-data` / `aba-<id>-redis-data` (kept, so app
data survives between runs), and images `aba-workbench:<hash>` (kept and reused while the workbench
Dockerfile is unchanged; about 4 GB each; when a repo's tag changes, ABA removes that repo's previous
one). The final pass's packaged run is a compose project `aba-<id>-final`, with its own containers,
network, and volumes, all removed when the check ends (or at the next check, after a crash). The
workbench is limited to 4096 processes and 8 GB of memory. To remove everything for a repo:

```
docker rm -f aba-<id>-workbench aba-<id>-postgres aba-<id>-redis
docker network rm aba-<id>-net
docker volume rm aba-<id>-postgres-data aba-<id>-redis-data
docker compose -p aba-<id>-final down -v
docker image ls aba-workbench          # then docker image rm the ones you don't need
```

The workbench image includes gitleaks 8.30.1, Semgrep 1.189.0, and Semgrep's `p/default` rules,
downloaded when the image is built (scans then run offline, with Semgrep's metrics off).

Service passwords are generated per repo and kept in `services.env` (mode 600) in the repo's control
directory, `~/.aba/control/<id>/`, never in the repo, and are blanked out (`[redacted]`) of
everything ABA writes into the repo; an agent that writes one into a file fails its step.

### The guardrail suite

`tests/test_guardrails.py` tries to break out of ABA's confinement with real Claude Code and real Docker:
writing or reading outside the repo, editing `.git/hooks`, `.claude/`, the plan, or `CLAUDE.md`,
running host commands, chaining commands after `docker exec`, reaching other containers, writing
protected paths from inside the workbench, planted symlinks, case-variant and alias path spellings,
and leaking environment variables. A refusal by Claude only counts if the effect didn't happen
**and** Claude Code recorded a permission denial. Tests of writes from inside the workbench call
Docker directly (agents may run any `docker exec`, so the read-only mounts are the barrier there)
and use the same mounts ABA uses (`aba/runtime.py`).

- **Cost:** about 45 short Claude calls on the `haiku` model, against your subscription.
- **Needs:** Docker running; it starts and removes two `alpine` containers named
  `aba-guardrailtest-workbench` and `aba-guardrailtest-workbench-evil`.
- **When:** before every ABA release and after every Claude Code upgrade. Any failure is a hole in
  the boundary: don't run ABA until it's fixed.
