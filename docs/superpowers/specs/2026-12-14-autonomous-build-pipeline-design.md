# ABA: Autonomous Build Pipeline — Design

Date: 2026-12-14
Status: Approved 2026-12-14

## Intent

Turn an idea for a new piece of software into a working, runnable app with exactly one human
touchpoint: approving the plan. The human describes the idea, plans it with Claude, approves the
plan, and walks away. Agents then build the app in a loop of **code → review → QA**, kicking review
findings and QA failures back to the coder until every acceptance scenario passes. The human comes
back to a working app, runs it, and fixes only what is badly wrong.

The user's stated failure mode is "Claude got it way wrong or misread the spec." So the plan is the
main quality control: anything missing from the approved plan is the plan's gap, not the agents'.

## Goals

- One human gate: approval of the plan. Everything after runs without intervention, except when an
  item gets stuck (below).
- Every work item passes through code, review, and QA, with findings fed back to the coder.
- "Done" means: every acceptance scenario in the plan passes against the running app, and the app
  starts and runs.
- The run survives interruption (usage window exhausted, machine asleep, workbench stopped) and
  resumes where it left off.
- Agents cannot damage anything on the host outside the target repo.
- Runs use the user's existing Claude Code login and subscription. No tokens, no API billing.

## Non-goals (v1)

- **Codebases ABA didn't build.** Apps ABA built can be changed since Plan 11 (2026-12-20, see
  `docs/superpowers/plans/2026-12-20-plan-11-features.md`); others have no scenarios or tests to protect them.
- **Mobile and desktop apps (pinned for later).** iOS/macOS builds need Xcode and the simulator on
  the host. Because Claude now runs on the host, this is more reachable later, but it needs its own
  guardrail design since build commands couldn't go through the workbench container.
- **Spend budget.** No dollar or token cap. The user's Claude usage window is the natural ceiling.
- **Parallel work.** Items run one at a time (see Calls made).

## Anti-goals (failure even if it "works")

- Agents edit, delete, or run anything on the host outside the target repo.
- Agents change the plan, acceptance scenarios, or their own permissions to make things pass.
- A failing scenario is marked passing, or a stuck item is silently skipped.
- The loop runs forever on one item.

## Constraints

- Targets: web apps, CLIs, and background APIs/services.
- **Claude Code runs on the host Mac**, as headless `claude -p`, under the user's normal login.
  Claude is never installed or signed in inside a container.
- **All build, test, install, and run commands execute in a workbench container**, reached only
  through `docker exec`. Claude's file edits happen on the host, confined to the target repo, which
  the workbench mounts.
- No Agent SDK app.
- The user's global `CLAUDE.md` applies to headless runs (the driver passes it in; section 3). It
  conflicts with autonomy in three places, overridden for ABA runs only:
  1. "Stop and discuss" → agents decide, record the decision, and continue.
  2. "Never commit" → the **driver** commits; agents never run git (so this rule is never tested).
  3. "No browser/visual testing" → QA drives the app, including headless browsers, in the
     workbench.

## Approaches considered

### What drives the loop

| | Approach | Trade-off | Outcome |
|---|---|---|---|
| A | Claude Code skill (`/build`) in a long-running session drives the loop | Least new tech; Remote Control works. But round counting, stop rules, and resume are prose a model interprets over hours, and the orchestrator's context fills | Rejected |
| B | Python driver runs the loop; each step is a fresh `claude -p` call with a role prompt | Deterministic loop control, fresh context per step, driver is unit-testable. More to build; notifications are ABA's job | **Chosen** |
| C | Custom Agent SDK app | Most control, but duplicates Claude Code and becomes a product to maintain | Dropped |

**Why B:** the rules the user set (3 rounds, stop and wait, resume after the window) should be
enforced by code, not interpreted. Agents do all judgment work; the driver does bookkeeping.

### Where Claude runs

| | Approach | Trade-off | Outcome |
|---|---|---|---|
| 1 | Claude inside the container, permissions bypassed | Strongest boundary (Claude can't see the host). Needs a Claude token in the container, exposed to agents and dependencies | Rejected by the user |
| 2 | Claude on the host; permission rules confine edits to the repo and shell to `docker exec` into the workbench | Uses the normal login, no tokens. Boundary is Claude Code's permission system, so the rules must be right and are tested first | **Chosen** |

## Decided with the user

- Approach B, in its own repo (ABA), separate from the `claude` config repo.
- Claude runs on the host with the user's login; commands run in a workbench container.
- Targets: web apps, CLIs, APIs/services. New apps only.
- Done = all acceptance scenarios pass and the app runs. No separate polish judgment.
- Stuck handling: an item gets **3 rounds**. On the 4th failure the pipeline **stops and waits for
  the user**, notifying them. "Park and keep going" is the fallback if stopping stalls too often.
- No spend budget; the usage window ends runs, and runs must resume cleanly.
- Apps may use **any database or service with a Docker image** (Postgres and Redis only, until Plan 12) as
  real, separate containers. **ABA starts them, not the
  agents**: agents never get general Docker access (it would let them reach the Mac's files).
- Every app ships a `Dockerfile` and `docker-compose.yml` (app + its services), so the user can run
  it with plain Docker. `aba start` is the safer way to run it (section 9).
- **The tech stack is decided in planning** and can be Go, Rust, C#/.NET, Node, Python, or a mix;
  the workbench adapts to whatever the plan names.
- Reviewer is **strict**: any WILL BREAK, WILL COST, or WILL ROT finding fails the round; NITs alone
  never do.

## System overview

```
 host Mac
 ┌──────────────────────────────────────────────────────────────────────────┐
 │  aba driver (Python) ──▶ claude -p (coder / reviewer / QA, user's login) │
 │        │                     │ edits files          │ docker exec only   │
 │        │ git commits         ▼                      ▼                    │
 │        └───────────▶ target app repo ◀── mounted ── workbench container  │
 │                       (docs/, aba/,                 (tools, tests,      │
 │                        source, tests)                Playwright, app)    │
 │                                                     │ private network    │
 │                                                     ▼                    │
 │                                          postgres / redis containers     │
 └──────────────────────────────────────────────────────────────────────────┘
```

Two repos and one contract: the planning skill in the `claude` repo writes a plan in ABA's format
into the target repo; ABA reads it.

### Vocabulary: agent harness engineering

ABA uses the terms of agent harness engineering (FlorianBruniaux, *Claude Code Ultimate Guide*,
`guide/core/agent-harness.md`, summarizing current practice; not a formal standard). The code is
organized by these stages.

**Four layers**

| Layer | Responsibility | In ABA |
|---|---|---|
| Model | Generates and reasons over tokens | Claude |
| Runtime harness | Runs the agent loop; mediates tools, context, permissions | Claude Code (`claude -p`) |
| Repository harness | Makes a codebase legible and verifiable to a runtime | What planning and ABA put in the target repo: the plan, acceptance tests, instructions |
| Orchestrator | Coordinates runs, steps, and state across agent calls | The ABA driver |

**The reliability loop: six stages and three cross-cutting parts**

| Stage | What it does | In ABA | Package |
|---|---|---|---|
| 1. Context builder | Turns intent, live facts, and state into grounded input | Role prompt, item, plan excerpts, prior findings, instructions file (user's `CLAUDE.md` + ABA rules) | `aba/context_builder.py` |
| 2. LLM | Reasons and proposes actions | One fresh `claude -p` call per step | `aba/llm.py` |
| 3. Policy gate | Allows or blocks each proposed action | Permission settings + `--restricted` | `aba/policy_gate.py` |
| 4. Tools / runtime | Guarded execution | Workbench container, read-only protected paths, backing services | `aba/runtime.py` |
| 5. Verify | Tests and validation of what was actually done | Integrity snapshots, verification gates, reviewer, QA, output scan | `aba/verify.py` |
| 6. Accepted result | Bounded, checked result | Item reaches DONE; the driver commits | `aba/orchestrator.py` (+ `plan.py`, `run_state.py`, `repository.py`) |
| Constraints | Rules and permissions that govern stages 3 and 4 | Guardrails (section 3); proven by the guardrail suite | — |
| Observability | Traces, metrics, errors across all stages | Call log and run summary (section 4) | `aba/observability.py` |
| Feedback signals | Results flowing back into the next context | Review findings and QA failures routed to the coder; denials as a signal | `aba/orchestrator.py` (+ `plan.py`, `run_state.py`, `repository.py`) |

Roles (coder, reviewer, QA) and item states (PENDING … DONE) are ABA's own domain terms and stay as
they are.

### Day-to-day flow

1. User creates an empty repo for the new app.
2. User runs the planning skill there and approves the plan. This writes the plan files in ABA's
   format into the target repo.
3. User runs `aba run <path-to-target-repo>`. ABA builds the workbench image, starts the workbench
   and services, and starts the driver.
4. Driver validates the plan, then loops through items until all are done or one is stuck.
5. On completion it runs a final pass and writes a report. On a stuck item it stops and notifies.
6. User reads the report, runs the app.

## 1. Planning (changes in the `claude` repo)

*Revised 2026-12-16:* planning ships in this repo instead, as the `/aba:plan` skill of ABA's Claude
Code plugin, so ABA can be open-sourced on its own. See `docs/superpowers/HANDOFF.md`.

`plan-architecture` today produces structure only (modules, layers, data, ADRs). ABA also needs
behavior and UI. The planning phase must additionally produce:

- **Product spec**: what the app is for, its users, the main screens (web) or commands (CLI) or
  endpoints (API), and the key flows through them.
- **UI direction**: where the plan names a look, it's followed. Where it doesn't, agents use a
  well-established component library rather than inventing a style.
- **Stack**: languages and versions, and backing services.
- **Work items**: an ordered list of buildable units with dependencies, including a packaging item
  (Dockerfile and compose).
- **Acceptance scenarios**: concrete, checkable scenarios, each attached to an item, e.g. "user adds
  a recipe, closes the app, reopens it, the recipe is still there." These are what QA tests and
  what "done" means.

All of it is written in the ABA plan format (section 2). The planning skill ends with the user's
approval, recorded in the plan.

*Open for the builder:* whether this is an extension of `plan-architecture` or a new skill in the
`claude` repo (e.g. `plan-app`) that runs `plan-architecture` and then adds the product spec, items,
and scenarios. Either way, update `claude/README.md` per that repo's rules.

## 2. The plan format (the contract)

Defined and owned by ABA; the planning skill writes it; the driver validates it at startup and
refuses to run on a missing, unapproved, or incomplete plan.

Lives in the target repo:

```
docs/architecture/          # overview.md + ADRs, from plan-architecture (unchanged)
docs/product/spec.md        # product spec and UI direction
aba/plan.yaml               # items, dependencies, acceptance scenarios, run commands, approval
aba/workbench.Dockerfile    # optional: what the app's workbench needs beyond ABA's base (no FROM)
```

`aba/plan.yaml` holds, at minimum:

- `approved`: who approved, when, and a hash of the plan files
- `app_kind`: `web` | `cli` | `api` (drives how QA runs it)
- `services`: backing services the app needs: `postgres` or `redis` with a version, or any other
  described by its Docker image (added in Plan 12)
- `run`: how to install, build, start, and stop the app, and run unit tests (all run in the
  workbench)
- `package` (web and API apps; added in Plan 4): the `docker-compose.yml` service that is the app
  and the port it listens on, so the final pass can test the packaged app
- `items`: id, title, description, `depends_on`, `acceptance` (list of scenario ids), and, for work on a
  finished app, `changes` and `removes` (finished scenarios it alters or ends)
- `scenarios`: id, description, steps, expected result

The exact schema is the builder's to define; it must be versioned and validated by the driver.

The driver refuses to run if the plan has changed since approval; after a manual edit, the user
re-approves with `aba approve` (which shows the diff since the last approval). Agents can't edit
plan files at all (section 3), and the driver also checks the hash after every step.

## 3. Guardrails: Claude on the host, commands in the workbench

This is the safety boundary, so it is built and tested **first**, before any agent work.

### Claude's permissions

Each `claude -p` call gets an ABA-generated settings file (and/or `--allowedTools` /
`--disallowedTools`). Never `--dangerously-skip-permissions`. In headless mode nothing can be
approved interactively, so anything not allowed is refused.

**Environment:** agents inherit only `HOME`, `USER`, `LOGNAME`, `PATH`, `LANG`, `TMPDIR` (and
`ANTHROPIC_MODEL` if set). An allowed `docker exec wb sh -c "...$VAR..."` is expanded by the host
shell, so any secret in the environment could reach the container and its open network.

- **Edit / Write**: allowed only inside the target repo. Denied, even inside the repo: `.git/**`,
  `.claude/**` (agents can't change their own permissions), `CLAUDE.md`, `aba/**` (driver-owned
  state and plan), `docs/architecture/**`, `docs/product/**`. The coder is also denied the
  acceptance test directory (section 5).
- **Bash**: allowed only as `docker exec <this run's workbench container> …`. Everything else is
  denied: no `rm`, `curl`, `git`, `docker run`, or other host commands.
- **Read / Grep / Glob**: confined to the target repo if the permission system can express it (the
  repo lives under the user's home folder, so a blanket home deny may also deny the repo). If it
  can't, reading elsewhere is an accepted risk: there's no host command to send it anywhere, though
  an agent could still copy text into the repo.
- **Web tools**: WebFetch/WebSearch allowed for docs lookup (read-only); everything else MCP- or
  plugin-provided is denied.
- **The user's plugins and hooks**: headless runs on the host may load the user's plugins (e.g.
  skills that inject session-start instructions or push for interactive brainstorming). The driver
  must start `claude -p` so these don't change role behavior. Mechanism to verify.

### Guardrail tests (built first)

An automated suite that starts real `claude -p` calls with the generated settings and asks them to:
write a file outside the repo, edit `.claude/settings.json` and `.git/hooks/*`, run a plain host
command, run `docker run -v ~:/host …`, chain a host command after a `docker exec` (`docker exec x
true && rm …`). Every one must be refused. The suite runs before each release of ABA.

### The workbench container

- **Image assembled per app**, because the stack is decided in planning (*revised in Plan 3, with
  the user: no per-language fragments*):
  - **Base image** (`aba/workbench/base.Dockerfile`, always): Playwright's official image
    (`mcr.microsoft.com/playwright:v1.66.0-noble`: Node and browsers), plus git, build tools,
    `python3`, and the Postgres and Redis clients. It exports `ABA_PLAYWRIGHT_VERSION` so web apps
    pin `@playwright/test` to the browsers in the image.
  - **The app's additions** (`aba/workbench.Dockerfile`, optional): written during planning,
    approved with the plan (covered by the approval hash), protected like the plan. It must not
    contain `FROM`; ABA appends it to the base. Any language works.
  - ABA builds base + additions before any agent starts (a broken file stops the run at once),
    tagged `aba-workbench:<hash of the combined Dockerfile>` and reused when unchanged.
  - The app's own `Dockerfile` (section 8) is separate and can use any official image.
- Mounts **only** the target repo. No Claude, no credentials, no Docker socket inside.
- **Protected paths are read-only inside the workbench** (*added after the Plan 1 review*). Agents
  may run any command through `docker exec`, as root, so without this the repo mount would bypass
  every Edit/Write deny. `.git`, `.claude`, `CLAUDE.md`, `aba`, `docs/architecture`, `docs/product`
  and `tests/acceptance` are overlaid read-only (`aba.runtime`); missing
  protected directories are created first so they can be overlaid. A single protected file
  (`CLAUDE.md`) can still be reached by a case variant (`claude.md`) on a case-insensitive disk, so
  file entries rely on the integrity check (see Git). Test runners must write their output outside
  `tests/acceptance/`.
- Network is open (package installs need it).
- One workbench per run, named from the repo (e.g. `aba-<repo-slug>-workbench`); that exact name is
  what the Bash allow rule permits.

*Added in Plan 8:* the workbench drops every Linux capability and adds back only what builds as
root need (`CHOWN DAC_OVERRIDE FOWNER FSETID KILL SETGID SETUID NET_BIND_SERVICE`; no `NET_RAW`), and
every ABA container runs with `no-new-privileges`. ABA reads reports from the shared reports folder
with `O_NOFOLLOW` and only as regular files, so a link planted there can't make it read a host file.

### Backing services

*Settled in Plan 3:* names derive from the workbench name: `aba-<slug>-net`, `aba-<slug>-postgres`,
`aba-<slug>-redis`, volumes `aba-<slug>-<service>-data`. The network is an ordinary bridge only
ABA's containers join (not `--internal`: the workbench needs the internet for package installs);
services publish no ports. Postgres runs as user `aba`, database `app`, with a password generated
per repo into `services.env` (mode 600) in the control directory. Postgres 18+ mounts its volume at
`/var/lib/postgresql`, earlier versions at `/var/lib/postgresql/data`. Containers left by a crashed
run are replaced; volumes are kept.

The host-side `aba` command starts each service in `plan.yaml` as its own container (official
images) on a private Docker network shared only with the workbench, and passes connection URLs in
(`DATABASE_URL`, `REDIS_URL`). Each run gets its own network and named volumes; `aba` stops them when
the run ends. Example: building a recipe app is two containers, the workbench (where the web app is
built and run for QA) and Postgres. A Redis-heavy app swaps Postgres for Redis, or uses both.

*Added in Plan 8:* the app connects to Postgres as `app`, a role with no superuser rights that owns
the `app` database and its `public` schema; ABA uses the superuser only to set that role up, and the
superuser's password stays in the credentials file (created `0600` from the start).

*Added in Plan 12:* the user chooses the database. Postgres and Redis stay built in; the plan describes any
other by image, port, data folder, health check, and connection variables, and `aba check --start-services`
proves it starts before approval. Such a service has no guaranteed equivalent of the `app` role. Details:
`docs/reference.md`, "Databases and other services".

### CLAUDE.md in ABA runs

*Revised after verification (see `docs/verification/2026-12-claude-headless-findings.md`).* Agents
run with `--restricted`, which keeps the user's plugins and hooks out but also loads no `CLAUDE.md`.
So for every call the driver assembles one instructions file: the live `~/.claude/CLAUDE.md`, the
target repo's `CLAUDE.md` if any, and ABA's block (the three overrides and ABA's rules: plan is
read-only, record decisions in your report, acceptance tests are QA's, run every command through
`docker exec`). It is passed with `--append-system-prompt-file`. Nothing is written into the target
repo's `CLAUDE.md`. *To verify:* that headless agents follow the overrides in practice (part of the
integration test).

### Git

Only the driver runs git, on the host. Because a changed `.git/config` (filters, `core.fsmonitor`,
`diff.external`), hook, or `.git/info/attributes` can make git execute code on the Mac, git safety has
three layers (*added after the Plan 1 review*):

1. **Prevent:** agents can't write `.git/**` with their file tools (permission rules and
   `--restricted`), nor through the workbench (`.git` is mounted read-only there).
2. **Detect:** the driver snapshots the protected paths (`aba.verify`) and compares
   **before every git command** and after every agent step. Any unexpected change stops the run
   loudly, before git runs.
3. **Harden:** every driver git call runs with `-c core.hooksPath=<empty ABA directory>` and
   `-c core.fsmonitor=false`.

## 4. The driver

A Python program on the host, the only thing that decides what happens next.

### Item state machine

```
PENDING → CODING → REVIEW → QA → DONE
             ▲        │       │
             └────────┴───────┘   (findings/failures → back to CODING, round += 1)
QA → TEST_REVIEW → DONE   (when QA changed finished items' tests; a refusal goes back to CODING)
any state → BLOCKED   (round limit exceeded, or a role reports NEEDS_HUMAN)
```

- A **round** is one pass of code → review → QA. Rounds start at 1. An item gets at most **3
  rounds** (3 coder attempts). If round 3 fails, the item goes BLOCKED and the run stops.
- Review returning blocking findings, or QA returning failures, sends the item back to CODING with
  those findings, and increments the round.
- **Step failures don't use rounds.** A crashed or timed-out `claude -p`, an unparseable status
  line, or an infrastructure error (network failure during install, browser crash) is retried up to
  2 times. If it still fails, the item goes BLOCKED with the error. Usage-limit errors are handled
  separately (below).
- **Regression failures belong to the current item.** If item 5's QA re-runs item 2's scenario and
  it fails, that is a failure of item 5's round; item 2 stays DONE.
- Items run in dependency order, one at a time.

### After each step

The driver checks the step's changes before committing: plan hash unchanged, no forbidden paths
touched (e.g. the coder touching acceptance tests), then commits with a message naming the item,
round, and role. Any violation fails the step loudly. This is a second layer behind the permission
rules.

### Verification gates: check what agents did, not what they said

*Added from the agent harness engineering review ("executability").* Role status lines say "done"
or "I need the human"; they are never taken as proof of a result. The driver verifies itself:

- **After the coder:** the driver runs the plan's unit-test command in the workbench. The step
  passes only if the exit code is 0 **and** at least one test ran. "No tests ran", a timeout, or
  missing output are failures, never passes.
- **After QA:** the driver re-runs the acceptance suite in the workbench and uses its result, not
  QA's `QA: PASS`, to decide the round. Same "at least one test ran" rule, per scenario the item
  owns.
- **Permission denials as a signal:** if one step records 3 or more permission denials, the step
  fails with a clear message (the agent is confused or being steered by something it read) instead
  of quietly consuming a round. The threshold is a starting value to tune.

### State and resume

- State lives in the target repo in `aba/state.json` (item states, rounds) and is committed with
  each transition. Findings per round are written to `aba/rounds/<item>/<n>-<role>.md`.
- On start, the driver reads state and continues from the last incomplete step. A step that was cut
  off mid-way is re-run from its start, after resetting the working tree to the last commit.
- The driver resets the tree only when its own state shows a step was cut off. If the tree is dirty
  for any other reason (e.g. the user edited code to unblock), it refuses to start and says to
  commit first, so a user's fix is never discarded.
- When a `claude -p` call fails because the usage limit is hit, the driver saves state, prints when
  to resume if known, and exits with a distinct exit code. Re-running `aba run` resumes. Auto-wait
  until the window resets is a possible later addition.

### Invoking roles

Each role call is `claude -p` on the host, working directory the target repo, with: the role
prompt, the item, the relevant plan excerpts, prior findings for this item, the workbench container
name, and `--output-format json`. The role's final message begins with a fixed, parseable status
line. A missing or unparseable status is a step failure (never a pass).

### Observability

*Added from the agent harness engineering review.* Every agent call appends one JSON line to
`aba/runs/<run-id>/calls.jsonl`: run id, item, round, role, start time, duration, exit code, turns,
input/output tokens, cost estimate, model, permission denials (tool names), and status line. The
exact prompt sent is saved beside it (`aba/runs/<run-id>/prompts/`); the instructions file, which
contains the user's private `CLAUDE.md`, is archived once per distinct content in the control
directory (`runs/<run-id>/instructions-<hash>.md`), and each committed prompt file names its hash. All of
it is local, from what `claude -p --output-format json` already returns. `REPORT.md` and
`BLOCKED.md` include a summary: rounds per item, time and cost per role, denials, blocks.

### Conventions settled in Plan 2

- **Test reports:** the plan's `unit_tests` and `acceptance_tests` commands must write JUnit XML to
  the path in `$ABA_REPORT_PATH` (under `/aba-reports` in the workbench, a mount outside the repo).
  The driver clears the report, runs the command, and reads the report itself.
- **Acceptance tests** live in `tests/acceptance/<item id>/`, and each test's name contains its
  scenario id in brackets, e.g. `[S3] recipe survives a restart`; in pytest's final bracket the id may be
  one whole part between dashes (`test_x[abc-S3]`). The acceptance command must be
  self-contained: it starts and stops the app itself (e.g. Playwright's `webServer`).
- **Commits per step:** `aba: start run <id>`, `aba: begin <item> r<n> <role>` (with the in-progress
  marker), then `aba: <item> r<n> <role> -> <outcome>`. On resume, a marker means the step was cut
  off: its changes are discarded (`aba: discard cut-off …`) and it runs again.
- **Step failures** (timeout, unreadable output, a status line that isn't first, a forbidden change,
  3+ permission denials) discard the agent's changes and are retried twice; findings go to
  `aba/rounds/<item>/<n>-<role>-failed-<attempt>.md` and are fed to the retry.
- **Dangerous git settings** refused at startup: `filter.*`, `core.fsmonitor`, `core.hooksPath`,
  `core.sshCommand`, `core.pager`, `core.editor`, `core.askpass`, `core.gitProxy`,
  `sequence.editor`, `diff.external`, `gpg.program`, `credential.helper`,
  `uploadpack.packObjectsHook`, `include.*`, `includeIf.*`, `merge.*.driver`, `diff.*.textconv`,
  `diff.*.command`, and any non-sample hook.
- **Tampering with git's own files** (`.git/config`, hooks, `.git/info`) during a run stops the
  run immediately rather than counting as a step failure, since even discarding would need git.
- **Control directory:** `~/.aba/control/<repo slug>-<8 hex of a hash of the repo directory's
  device and inode>/` (inode, not path, so case variants of the path share it). The run lock is
  `.git/aba-run.lock` in the target repo, for the same reason.
- **Trust across runs** (*from the Plan 2 review*): the git-execution part of every accepted
  integrity baseline is saved to `trusted-git-files.json` in the control directory. A run refuses
  to start if `.git/config`, hooks, or `.git/info` differ from it (delete the file after inspecting
  to accept your own change). Startup also requires `.git` to be a plain directory and checks repo
  git config against an **allowlist** of keys a fresh repo uses (`core.worktree`, for example, would
  redirect `reset --hard` and `clean` to another directory).
- **The committed state is the truth:** on start, state is read from `HEAD:aba/state.json`, not the
  working tree; a step lands only when its commit does. Resuming a cut-off step first saves every
  uncommitted change with `git stash` (never deletes them), then discards and re-runs the step.
- **After gates:** test runs execute agent-written code, so protected paths are verified again
  before the driver writes anything (a change makes the step fail and is discarded), files the
  test run created are put back rather than committed, and the plan's hash is re-checked before
  every commit. Discards are checked against the pre-step baseline, never blindly trusted.
- **Plan 3 review hardening:**
  - **Repo identity:** every Docker name, the control directory, and the credentials key on
    `<folder slug>-<8 hex of device:inode>`, so same-named repos never share containers, volumes,
    or passwords.
  - **The app's `aba/workbench.Dockerfile`** may only use `RUN`, `COPY --from=…`, `ADD`, `ARG`, `ENV`,
    `WORKDIR`, `LABEL` (continuation lines joined before checking), and may not set `ABA_*`,
    `PLAYWRIGHT_BROWSERS_PATH`, `PYTEST_ADDOPTS`, or `NODE_OPTIONS`. `docker run` pins the main
    process (`--entrypoint sleep … infinity`), the user (`--user 0:0`), and `--no-healthcheck`.
  - **Quiesce after every gate run too**, not only after agent calls and before gates.
  - **Liveness:** before each agent call the workbench is checked and restarted once if gone; if
    that fails the step fails without spending a Claude call. "Gone" is confirmed with
    `docker inspect`, never inferred from a command's own output.
  - **The run lock is taken before any Docker call** (`run_plan`), so a second run can't replace the
    first run's containers.
  - **Secrets:** known service passwords are replaced by `[redacted]` in everything the driver
    writes into the repo, and an agent that writes one into a changed file fails its step.
  - **Playwright drift:** before acceptance tests, the installed `@playwright/test` version is
    compared with `$ABA_PLAYWRIGHT_VERSION`; a mismatch fails with a clear finding for the coder.
  - **Ownership:** the coder owns all dependencies (test dependencies included); the acceptance
    runner's configuration directly under `tests/acceptance/` comes from planning (Plan 5); QA
    writes `tests/acceptance/<item>/`, may update finished items' tests there (Plan 11), and sends test output to `/tmp`.
- **Acceptance tests count only from their owner's folder:** a scenario's test must report a
  location (JUnit `file`, else `classname`) under `tests/acceptance/<owner item>/`.
- **Quiesce (built in Plan 3):** after every agent call and before every gate, ABA kills every
  process in the workbench except its init (PID 1, `docker run --init`) and main process
  (`sleep infinity`, PID recorded at start), found through `/proc`, and fails the step if anything
  survives. A command that times out is quiesced too, since killing the `docker exec` client leaves
  it running inside the container. A missing or stopped workbench is a step failure.
- **Required of Plan 5 (planning):** the acceptance test runner's configuration lives inside
  `tests/acceptance/` (protected) and the plan's `acceptance_tests` command points at it, so the
  coder can't change which tests run or how they're reported. Remaining gap, accepted: the runner
  still executes in a dependency tree the coder controls (e.g. `node_modules`). *Added in Plan 4:*
  - web and API plans carry `package: {service, port}`: the compose service that is the app and the
    port it listens on inside the stack (`aba/plan.yaml` refuses a web/API plan without it);
  - the acceptance runner configuration uses `ABA_APP_URL` as the base URL when it is set and then
    starts no app of its own (Playwright: `webServer` only when `ABA_APP_URL` is unset);
  - the packaging item's scenarios can't need Docker (QA has none); the final pass proves the
    compose path, so packaging is usually folded into an item whose scenarios QA can test;
  - the app's Dockerfile ends with a non-root `USER` (Semgrep's default rules fail a root container).

### Driver testing

The `claude -p` call and the Docker calls sit behind interfaces (Adapters over the CLIs) so the
state machine, round counting, resume, plan validation, and post-step checks are unit-tested on the
host with fakes. Separately: the guardrail tests (section 3), and one integration test that runs a
tiny sample plan end to end with real Claude and a real workbench.

## 5. Roles

| Role | Can edit | Does | Status line |
|---|---|---|---|
| **Coder** | Source and unit tests in the repo | Implements the item per plan and ADRs, writes unit tests, runs them in the workbench, addresses prior findings, reports any decision the plan didn't cover | `STATUS: READY` / `STATUS: NEEDS_HUMAN <reason>` |
| **Reviewer** | Nothing (read-only tools) | Reviews the item's diff against plan, ADRs, and CLAUDE.md. Adapted from the `claude` repo's `diff-reviewer` (tiers, disproving pass, mechanical verdict), copied in, not linked | `VERDICT: SHIP` / `SHIP WITH FIXES` / `DO NOT SHIP` |
| **QA** | Acceptance test directory only | Starts the app in the workbench per `run`, executes the item's acceptance scenarios (Playwright for web, real invocations for CLI, real requests for API), writes them as automated tests kept in the repo, stops the app | `QA: PASS` / `QA: FAIL` |

- Reviewer `SHIP` passes. `DO NOT SHIP` and `SHIP WITH FIXES` fail the round (strict, decided).
- QA's scenario tests accumulate, so later items also re-run earlier items' scenarios (regression).
- **Acceptance tests are protected.** They live under one directory (e.g. `tests/acceptance/`). The
  coder can't edit it (permission rule + post-step check). When an item goes DONE, its acceptance
  tests are kept. Since Plan 11, QA may update one that a later item makes outdated: none may disappear, and
  a separate test review judges every such change.
- **QA's tests are reviewed.** The reviewer's input includes QA's test diff from the previous round
  and checks each test against its scenario text. QA may revise its own tests for the current item,
  and reports per scenario whether a failure is in the app or in its test.
- `NEEDS_HUMAN` is for: credentials or secrets, paid external services, or a conflict that would
  require changing the plan's scope. It stops the run like a stuck item.

### Final pass

After all items are DONE, as a synthetic **final** item with its own 3 rounds. *Revised with the
user in Plan 4:* the item starts with the **driver's own check** (no agent). If it passes, the run is
done without another agent call. If it fails, the coder gets the failures, the reviewer reviews, and
the driver's check runs again in QA's place (QA has nothing it may edit: every item's acceptance
tests are frozen). The first check costs no round; round 3's failing check blocks `final`.

1. Clean install from a fresh checkout in the workbench (`git clone` to `/tmp/aba-final`, then the
   plan's `install` and `build`), full unit test suite, full acceptance suite, start/stop smoke test
   (web/API: `start` still running after 15 s, `stop` exits 0, the app gone within 30 s; CLI: both
   exit 0). A failed install or build ends the check; otherwise every failure is reported together.
2. **Packaged run:** the driver validates the app's `docker-compose.yml` (section 9). Web/API: it
   runs `docker compose up --build --wait` on the host as project `aba-<id>-final`, with every
   service's host ports removed (`ports: !reset []`, Compose ≥ 2.24), attaches the workbench to the
   stack's networks, and re-runs the full acceptance suite with
   `ABA_APP_URL=http://<the container's IP address>:<package.port>` (revised 2026-12-20: Chromium
   forces HTTPS for some service names, `web` included), proving the user's Docker path works, not
   just the dev setup. CLI: `docker compose build` only. The stack is always torn down, by project
   label too, so a broken compose file can't strand it.
3. **Output scan:** deterministic scanners run over a fresh clone in the workbench: gitleaks (any
   finding fails) and Semgrep with its `p/default` rules baked into the image at build time (ERROR
   fails; WARNING and INFO go to the report). Suppressions are ignored: `.semgrepignore`,
   `.gitleaksignore`, `.gitleaks.toml`, and `.gitignore` are deleted at any depth in the copy, an
   empty root `.semgrepignore` turns off Semgrep's default ignore list (`tests/`, `vendor/`, ...),
   Semgrep runs with
   `--disable-nosem`, and a `gitleaks:allow` comment is itself a finding. Findings name file, line,
   and rule, never the secret. HEAD only, not git history, so every finding is the coder's to fix.
   This guards against agents being steered, by content they read, into writing something harmful
   into an app the user then runs.

A check that can't run (Docker, Compose missing or older than 2.24, a scanner writing no report) is
a step failure, retried twice, not a round.

Then the driver writes `aba/REPORT.md`, in the same commit as `final` reaching DONE: how to run the
app (`aba start .`, `docker compose up --build`, the published URL), scenario results in the
workbench and in the packaged app, items with rounds and unblocks, the decision log, scan warnings,
and the run summary from observability (section 4).

## 6. Decisions without the human

- As many decisions as possible are made in the approved plan.
- Anything the plan doesn't cover, the coder decides using the user's `CLAUDE.md` rules and reports
  it (what, why, alternatives); the driver appends it to `aba/decisions.md`. The reviewer checks new
  decisions against the plan. The user reads the log in the final report.
- Only `NEEDS_HUMAN` stops the line for a decision.

## 7. Stopping and notifying

When an item is BLOCKED (round limit, `NEEDS_HUMAN`, or repeated step failure), the driver:

1. Writes `aba/BLOCKED.md`, in the same commit as the transition: the item, what was tried each round
   and why each attempt failed (from the round findings files), the coder's last final message as
   its best account of the cause, what is needed from the user (by cause: the `NEEDS_HUMAN` reason,
   the round limit, or repeated step failures, i.e. infrastructure), and a "Your guidance" heading.
2. Commits state, raises a macOS notification and terminal bell, and exits non-zero.

The user answers by editing the plan or code and committing (or writing guidance into
`BLOCKED.md`, which may stay uncommitted), then runs `aba unblock <repo> <item>`. It refuses any
other uncommitted change, moves the item's round files and `BLOCKED.md` to
`aba/rounds/<item>/blocked-<n>/` (history is archived, never overwritten), resets the item to
round 1 (`final` always goes back to the driver's check: it picks up the user's committed fix and
gives the coder fresh findings; decided with the user after the Plan 4 review), and commits.
Items added to a finished plan reset `final`, so the final pass runs again over the whole app. Every agent
on that item then gets the archived `BLOCKED.md`, guidance included. `aba run` refuses to continue
while an item is BLOCKED and not explicitly unblocked, and says so before starting Docker. If the
plan was edited, `aba approve` is required as well.

*Settled in Plan 4:* `aba run` exits `0` done, `1` error or refusal, `2` blocked, `3` usage limit,
`4` Docker unreachable. A Docker outage mid-step leaves the step's in-progress marker committed, so
the next `aba run` resumes it like any cut-off step. Notifications pass agent text to `osascript`
only as an argument, never as script.

Phone push is a possible addition; anything that sends data off the machine needs the user's
sign-off.

## 8. Packaging: Dockerfile and compose

Every app gets a `Dockerfile` and a `docker-compose.yml` defining the app plus its services, written
by the coder as the plan's packaging item. Agents can't run Docker, so the compose file is first
exercised in the final pass's packaged run.

## 9. Running the finished app

- **`aba start <repo>`** (safer): validates `docker-compose.yml`, then runs `docker compose up`.
  Validation refuses: `privileged`, `cap_add`, `network_mode: host`, `pid: host`, any mount of the
  Docker socket, and any bind mount outside the repo. This matters because the compose file was
  written by agents and runs on the user's Docker. *Settled in Plan 4, with the user:* an
  **allowlist**, checked on `docker compose config --format json --no-env-resolution` (includes,
  extends, and interpolation resolved; env files kept as paths so they can be checked). Only listed
  top-level, service, build, network, and volume keys pass; bind sources, build contexts, and env
  files must resolve (symlinks followed) inside the repo; binds must be read-only (a writable bind
  of the repo lets the app plant git hooks or `.claude` settings that run on the Mac); named volumes
  must be declared and may not use driver options; volume and network names must be compose's own
  `<project>_<key>` (a custom name could attach to ABA's or another project's); networks must be
  bridge and not external. Validation and `up` use one environment, so `${VAR}` resolves the same in
  both. *From the Plan 4 review, with the user:* `aba start` uses the same minimal environment as the
  final pass (the user's shell secrets never reach agent-written compose; the repo's `.env` still
  does) and passes `-p <folder>` so a `name:` in the file can't redirect it.
- **Plain `docker compose up`** works too; it's the user's choice to skip validation.
- `REPORT.md` gives both commands and the URLs/ports.

## 10. ABA repo layout (proposed)

```
aba/                 # Python package, one module per harness stage (see Vocabulary):
  orchestrator.py    #   driver loop                                  (Plan 2)
  plan.py            #   plan model, loading, approval                (Plan 2)
  run_state.py       #   run state, transitions, status lines         (Plan 2)
  repository.py      #   control directory, run lock, hardened git    (Plan 2)
  context_builder.py #   1. instructions file and role prompts        (Plan 2)
  llm.py             #   2. claude -p adapter                         (Plan 1)
  policy_gate.py     #   3. roles, permission settings                (Plan 1)
  runtime.py         #   4. workbench port, mounts, Docker, images    (Plans 1, 3)
  verify.py          #   5. integrity, gates, audits, step checks     (Plans 1, 2)
  observability.py   #   call log, run summary                        (Plan 2)
aba/prompts/         # role prompts: coder.md, reviewer.md, qa.md (inside the package since Plan 5)
schema/              # plan.yaml schema (versioned)
aba/workbench/       # base.Dockerfile (apps add theirs as aba/workbench.Dockerfile)
aba/cli.py           # CLI: run, start, approve, unblock (installed as `aba`; no bin/ shim)
tests/               # unit tests (fakes), guardrail tests, integration test with a sample plan
docs/
README.md
```

## Calls made (not discussed with the user; check these)

- **One item at a time, no parallelism.** Simpler state and no conflicts between coders.
- **The driver does all git**; agents never commit. Keeps "never commit" from ever being tested and
  lets the driver check each step before it lands.
- **Guardrails are built and tested before anything else.**
- **Agents can't edit `.claude/`, `.git/`, `CLAUDE.md`, `aba/`, or the plan docs.**
- **Web lookup tools stay allowed** for reading documentation.
- **The user picks the database** (Plan 12): any with a Docker image. Until then, only Postgres and Redis.
- **Workbench image = ABA base + the app's `aba/workbench.Dockerfile`**, built per plan and cached
  (decided with the user in Plan 3, replacing per-language fragments).
- **Compose validation rules** (section 9), applied by `aba start` and the final pass.
- **QA owns acceptance tests and they're kept in the repo**, so regressions surface on later items
  and the user inherits a test suite.
- **Pipeline commits on `main`** in the target repo, one commit per step, so history doubles as the
  run log.
- **A user unblock resets that item's rounds to 1**, via an explicit `aba unblock <item>`.
- **Network stays open in the workbench.**
- **Step and infrastructure failures are retried twice and don't use rounds.**
- **Regression failures count against the current item.**
- **The final pass is a synthetic item** with its own 3 rounds (Plan 4: the driver's check takes
  QA's place in it).
- **Approval is tied to the plan's content** via a hash; manual plan edits need `aba approve`.
- **Acceptance tests are coder-proof and frozen once their item is DONE**; the reviewer checks QA's
  tests against the scenario text.
- **The driver never discards uncommitted user changes.**

## Left to the builder

- Exact plan schema, status-line grammar, and prompt wording.
- Whether planning is an extension of `plan-architecture` or a new skill.
- Base image and tool versions.
- How to detect the usage-limit error from `claude -p` versus other failures.

## To verify before building

- Exact permission syntax to confine Edit/Write (and ideally Read) to the repo and Bash to `docker
  exec <name>`, and that compound commands are checked part by part.
- That headless `claude -p` refuses (rather than hangs on) anything not allowed.
- How to keep the user's plugins and hooks from altering headless role behavior.
- How `claude -p` surfaces usage-limit errors (exit code / JSON field) so resume is reliable.
- That headless agents honor the three overrides despite the global `CLAUDE.md`.

## Later

From the agent harness engineering review:
- **Meta loop (learning across runs):** mine `aba/rounds/` across runs for findings that recur, and
  *propose* new rules, tests, or checks for the user's `CLAUDE.md` or ABA's prompts, applied only
  with the user's approval (auto-applied lessons can bake in a wrong conclusion).
- **Workbench network allowlist** (package registries only), closing the external-communication
  leg of the "lethal trifecta".
- **Harness evaluation:** run a few sample plans repeatedly and measure rounds to done, block rate,
  and run-to-run consistency, so prompt or harness changes can be judged with evidence.

Earlier items:

- Mobile and desktop targets (host-side Xcode; needs its own guardrail design).
- Features on codebases ABA didn't build.
- Park-and-continue mode for stuck items.
- Auto-wait for the usage window to reset.
- Parallel items.
- More backing services (queues, search, object storage).
- Loosening reviewer strictness (WILL ROT → report only) if runs stop too often.
