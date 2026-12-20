<p align="center">
  <img src="ascii-logo.png" alt="ABA: App Builder Automation" width="291"><br>
  <em>(App Builder Automation)</em>
</p>



<p align="center">
  <a href="https://github.com/dlenhart/ABA/actions/workflows/test.yml"><img src="https://github.com/dlenhart/ABA/actions/workflows/test.yml/badge.svg" alt="tests"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
</p>

Plan an app with Claude, approve the plan, and walk away: ABA builds it.

ABA is a Claude Code plugin plus a small Python program. In Claude Code, `/aba:plan` interviews you
about the app, settles its architecture with you, and writes a plan: work items, and acceptance
scenarios that say what "done" means. When you approve it, ABA runs Claude Code agents in a
code → review → QA loop, one item at a time, until every scenario passes, both in a development
container and in the packaged app. Then it writes a report and you run the app with
`docker compose`.

Claude runs on your Mac under your own Claude Code login. Every build, test, and run command goes
through `docker exec` into a per-app workbench container, and permission rules confine the agents to
the app's repo. See [Security model](#security-model) for what that does and doesn't protect.

**Status:** v0.1, the first public release. macOS only. It builds new apps (web apps, HTTP APIs,
and command-line tools) from scratch, and adds to, changes, or removes features in apps it built; it
doesn't change other codebases.

**You need:** a Mac, [Docker Desktop](https://www.docker.com/products/docker-desktop/) (Compose 2.24
or newer), [uv](https://docs.astral.sh/uv/), and [Claude Code](https://claude.com/claude-code) signed
in with a Claude subscription. ABA uses your Claude Code login only; it doesn't support API keys.
Read [Usage and terms](#usage-and-terms) before your first build.

**How it was built:** the design, every implementation plan, and the handoff notes between sessions
are in [docs/superpowers/](docs/superpowers/), starting with the
[design](docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md). The headless Claude
Code behaviour the guardrails rely on is in
[docs/verification/](docs/verification/2026-12-claude-headless-findings.md).

## Building an app, step by step

### 1. One-time setup

Install [uv](https://docs.astral.sh/uv/) (`brew install uv`), [Docker Desktop](https://www.docker.com/products/docker-desktop/)
(Compose 2.24 or newer), and [Claude Code](https://claude.com/claude-code), signed in. Then add the
plugin, which gives Claude Code the `/aba:plan`, `/aba:feature`, and `/aba:resume` skills. In Claude Code:

```
/plugin marketplace add dlenhart/ABA
/plugin install aba@aba
```

The first time you run `/aba:plan`, it finds the `aba` command missing and gives you the command
to install it: the plugin's own `scripts/install.sh`. Run that in a terminal.

The script installs the `aba` command with uv, offers to build the workbench image now (several
minutes, about 4 GB; `--build-image` or `--no-build-image` to decide up front), and ends with
`aba doctor`, which checks macOS, Docker, Compose, and Claude Code's sign-in and says how to fix
anything missing. It installs nothing else, and is safe to run again. `/aba:plan` runs `aba doctor`
when it starts and again before a build.

**From a clone instead** (to work on ABA): `git clone https://github.com/dlenhart/ABA`, then
`scripts/install.sh` in it (an editable install, so your changes take effect), and in Claude Code,
from the clone, `/plugin marketplace add ./` and `/plugin install aba@aba`. To try a change to the
skills without reinstalling, start Claude with `claude --plugin-dir <the clone>`.

### 2. Make an empty repo for the app

```
mkdir ~/code/recipes && cd ~/code/recipes && git init
```

A new app starts in an empty repo, and ABA commits to its current branch after every step.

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
  scenario id in brackets (`[S1] adds a recipe`, or pytest's `test_adds[soup-S1]`, where the
  id is a whole part between dashes). The acceptance command starts and stops the app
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

In Claude, `/aba:resume` in the app's repo does all of this with you: it runs `aba status`, reports
a finished build, helps with a block, and continues a stopped one in the background. Or, by hand:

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

### 7. Add, change, or remove a feature with `/aba:feature`

In a finished app's repo, start Claude Code and type `/aba:feature` followed by what you want. It reads the
app, asks about the change, and **shows what the change would alter, remove, or break before you approve**.
That's the only step you take part in: after `approve`, ABA builds it and solves the rest itself.

- **Before any agent runs,** ABA checks that the app still passes its own tests. If your own edits broke
  something, the coder fixes it as part of the work.
- **Only the new items are built,** and every earlier scenario is tested again along with them.
- **Earlier tests the change makes outdated** are updated by QA. A separate reviewer then judges each update:
  did the change require it, and does the test still check as much? `aba/REPORT.md` links the diff, because
  agents are judging agents here, and a test that checks less than before could hide a problem.
- **Nothing finished changes silently.** An item lists the finished scenarios it changes under `changes` and
  the ones it takes away under `removes`. `aba check`, `aba approve`, and `aba run` refuse a plan that edits or
  drops one without listing it, and `aba approve` shows each change as "today" and "after".

ABA still stops for what no agent can supply (a key, a paid service), or when an item fails all 3 rounds.

## Usage and terms

ABA runs Claude Code non-interactively (`claude -p`), many times per build, unattended, under your
own Claude Code login, meant for a personal subscription login (Pro, Max, or Ultra; Team and
Enterprise seats are under Anthropic's Commercial Terms instead). ABA doesn't check which kind of
login it is. What Anthropic's terms say about this, quoted as of December 2026 (not legal advice;
read the sources):

- The [Consumer Terms](https://www.anthropic.com/legal/consumer-terms), which cover the personal
  plans, prohibit accessing the services "through automated or non-human means, whether through a
  bot, script, or otherwise", "except when you are accessing our Services via an Anthropic API Key
  or where we otherwise explicitly permit it".
- Claude Code's [authentication docs](https://code.claude.com/docs/en/authentication) describe a
  subscription token (`claude setup-token`): "Use this for CI pipelines and scripts where browser
  login isn't available." (ABA doesn't pass that token to its agents; it needs a normal `claude`
  sign-in.)
- Claude Code's [legal and compliance page](https://code.claude.com/docs/en/legal-and-compliance):
  "Advertised usage limits for Pro, Max, and Ultra plans assume ordinary, individual usage of Claude
  Code and the Agent SDK", and "Developers building products or services that interact with
  Claude's capabilities, including those using the Agent SDK, should use API key authentication
  through Claude Console or a supported cloud provider."

No source settles whether unattended `claude -p` runs like ABA's are allowed on a subscription
login. Decide for yourself whether your use fits. ABA doesn't use an API key, even one set in your
shell: its agents get only an allowlisted environment.

Usage: a build's agent calls count against your plan's limits, which "are shared across Claude and
Claude Code" ([Anthropic support](https://support.claude.com/en/articles/11145838-use-claude-code-with-your-pro-max-or-ultra-plan)).
When a limit is reached ABA stops and resumes later (`aba run .` or `/aba:resume`). If you've turned
on usage credits ([extra usage](https://support.claude.com/en/articles/12429409-extra-usage-for-paid-claude-plans)),
requests "switch to pay-as-you-go pricing on usage credits and keep working" instead: ABA then
doesn't stop at your limit, and an unattended build keeps spending.

Cost: the two builds recorded so far, on Sonnet (`ANTHROPIC_MODEL=sonnet`, or `approve sonnet` in
`/aba:plan`): a one-item CLI at about $0.33 at API prices, and a three-item CLI at about $0.84 (15
agent calls); bigger apps cost more. Each build's `aba/REPORT.md` shows its estimate.

## Security model

ABA lets AI agents write and run code on your Mac unattended. Here is what stands between them and
the rest of your machine, and what doesn't.

**What ABA guards:**

- **Agents can't run commands on your Mac.** They run as `claude -p --restricted` (your other
  plugins and hooks stay out). Claude Code's edit tools may write only inside the app's repo, and
  not its protected paths; the only shell command an agent may run is `docker exec` into its
  workbench.
- **Every command runs in the workbench container,** never on your Mac. The repo is mounted there;
  the plan, the product and architecture docs, ABA's own files, `.git`, `.claude/`, `CLAUDE.md`, and
  the acceptance tests are mounted read-only there, and ABA checks after every step that none of
  them changed except as allowed (QA writes its own item's tests, and may update
  finished items' tests that the current one makes outdated, which a second agent then reviews).
- **The workbench is cut down:** no Linux capabilities beyond what builds as root need (no raw
  sockets), no way to gain privileges through setuid programs, at most 4096 processes and 8 GB of
  memory, and no ports published on your Mac.
- **Agents get no secrets from your shell:** their environment is an allowlist (`HOME`, `PATH`,
  and a few more), so tokens and keys in your shell never reach them or the container.
- **ABA decides, not the agents:** it runs the tests itself, reads their reports without following
  links (and refuses odd or huge ones), and commits only what passes its checks. Service passwords
  live outside the repo and are blanked out of the reports and round files ABA writes into it.
- **Postgres** runs on a private network, and the app connects as a role with no superuser rights.
- **The packaged app is checked before Docker runs it:** its `docker-compose.yml` must stay within
  an allowlist (see [below](#what-docker-composeyml-may-contain)); it and `.env` must be plain
  files; host ports are stripped in the final pass. `aba start` applies the same allowlist, then
  runs the file as written, including any ports it publishes (Docker binds them on all interfaces,
  so your local network can reach them, unless the file says `127.0.0.1:…`).
- **The output is scanned:** gitleaks for secrets and Semgrep's default rules, with suppressions
  ignored.
- **The boundary is tested:** [the guardrail suite](#the-guardrail-suite) tries to break out with
  real Claude Code and real Docker.

**What it doesn't guard:**

- **The workbench has network access:** the internet, your local network, and services listening
  on your Mac (through `host.docker.internal`). Agents install packages that way, so code they write
  or run could also send data out (the repo, and anything the build can see).
- **Agents can look things up on the web** (Claude Code's WebFetch and WebSearch tools), and those
  run on your Mac, outside the workbench: another way data can leave.
- **Agents see your global `CLAUDE.md`** (it's part of their instructions), so don't keep secrets in
  it.
- **Dependencies aren't vetted.** Whatever packages the agents choose come from public registries.
- **Prompt injection.** Text an agent reads (a package's README, a web page, an error message) can
  steer it. The limits above still hold, but within them a steered agent can write bad code.
- **Docker Desktop is the boundary** between the workbench and your Mac, and the repo itself is
  writable from the workbench.
- **Your Claude login is used** for every agent call, and counts against your plan.
- **The finished app is agent-written code.** Review it before you deploy it, give it real data,
  or run it outside Docker.

## Commands

```
aba doctor [--build-image]       # check this Mac is ready to build; optionally build the workbench image
aba status <repo>                # where the build stands and what to do next (read-only; exit 0 done, 2 blocked)
aba --version
aba check <repo>                 # check the plan files before approving (read-only)
aba approve <repo> [--commit] [--dry-run]   # show what changed since you last approved, and approve (--dry-run: only show)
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
- **Earlier tests.** A later item, in a first build too, can make an earlier item's test outdated. QA may
  update it in place, but no test may disappear unless its scenario is changed or removed, and a test review
  follows. When only QA's tests are at fault (untagged, skipped, missing), QA retries without using a round.
- **Done.** After the last item, ABA runs the final pass (below) and writes `aba/REPORT.md`: how to
  run the app, each scenario's result in the workbench and in the packaged app (a CLI's image is only
  built, not tested), the decisions the
  agents made, scan warnings, and the run summary.

### The final pass

When every planned item is done, ABA checks the whole app itself, with no agent:

1. A fresh `git clone` in the workbench, the plan's `install` and `build`, the unit tests, and every
   acceptance scenario.
2. A smoke test: `start` keeps running for 15 s and stops with `stop` (CLI apps: both exit 0).
3. The packaged run: ABA validates `docker-compose.yml`. Web and API apps: `docker compose up` as
   its own project with host ports removed, a wait of up to 60 s for the app to accept connections,
   then the acceptance suite again with
   `ABA_APP_URL` set to the app container's IP address and `package.port` (not the service's name:
   Chromium forces HTTPS for names like `web`). CLI apps: `docker compose build` only.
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
reach the compose file; the repo's `.env` still does) and the folder's project name. `privileged`,
`cap_add`, host namespaces (`network_mode`, `pid`, `ipc`), devices, `security_opt`, `container_name`, secrets, configs, and external networks or volumes
are refused. Plain `docker compose up` skips this check; that's your call.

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
everything ABA writes into the repo; an agent that writes one into a file fails its step. The app
connects to Postgres as `app`, a role with no superuser rights that owns the `app` database. A
Postgres volume created before v0.1 keeps tables owned by the superuser, which the app can't change:
remove it (`docker volume rm aba-<id>-postgres-data`) and let ABA create a fresh one.

## Working on ABA itself

Same prerequisites as step 1 above, from a clone; `uv sync` installs the pinned Python 3.12 and the
test tools. [CLAUDE.md](CLAUDE.md) says how the repo is worked on (for people and for Claude).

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

### Code layout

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
that lists this repo itself. `skills/plan/` is `/aba:plan` (`SKILL.md`; `architecture.md`, the
architecture method adapted from the `plan-architecture` skill; `build.md`, how a build is started
and watched; and `templates/`), `skills/feature/` is `/aba:feature`, and `skills/resume/` is `/aba:resume`; both use the same `build.md`.

Tests mirror the modules (`tests/test_<module>.py`; the plugin's in `tests/test_plugin.py`), with shared fakes in `tests/fakes.py` and repo
helpers in `tests/helpers.py`. `aba/prompts/` holds the role prompts and `aba/workbench/` the workbench
Dockerfile, inside the package so a non-editable install carries them. `schema/plan.schema.json` is generated from the plan model: `uv run python -m aba.plan`.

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
