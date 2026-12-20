# ABA: where things stand (handoff for the next session)

Updated 2026-12-20. ABA is going open source as a Claude Code plugin; see "Decided 2026-12-16" below.
Plan 4 was finished 2026-12-14 (reviewed, fixed, end-to-end passed).
Read this first, then the design: `docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md`.

**Resume here** (the user says "resume aba"; written 2026-12-20):

1. `/aba:feature` (Plan 11) is committed (`320396b`). After it, the README was rewritten to be friendlier and its
   details moved to `docs/reference.md`; check `git status` for whether that is committed.
2. Next trial, by the user in `~/Desktop/current_programs/aba_test3`: `/aba:feature pin a note to the top`. It is
   the first to change stored data: existing notes must survive, and S2 (newest first) changes. Then a trial
   that removes something (the pin feature will do). Both spend the user's Claude usage.
   Start Claude there with `claude --plugin-dir "<this clone>"`.
3. After each trial, check the result from here: `git log`, `aba/REPORT.md`, and the
   `aba/rounds/<item>/*-old-tests.patch` it links (is the test as strict as before?).
4. Then plan todo 2 below, any database: write the plan, get a go-ahead, build.

Plans 1 to 11 are built and reviewed, the GitHub repo is public, and CI passed on the last push checked
(`55bc299`). Tests at this point: 621 fast, 20 real-Docker.

**The manual test plan (`docs/superpowers/TEST-PLAN.md`) was finished 2026-12-20; the user is happy with
the results.** Three things it didn't show: a first-time workbench image build (test 3 reused an image),
the fixed discard path in a live build (the Docker and unit tests cover it), and a blocked item's
`/aba:resume`. The two builds:

| App | Result | Cost | What it found (fixed in Plan 10) |
|---|---|---|---|
| `aba_test2`, tip calculator (CLI) | 9/9 scenarios; crashed once, resumed; I3 took 3 rounds | about $2.06 | Discarding a step crashed the build; a scenario tag among several pytest parameters wasn't counted |
| `aba_test3`, notes (web, Postgres) | 8/8, also packaged; I1 to I3 in one round each; `final` blocked once | about $2.51 | Chromium forces HTTPS for the host name `web`; failed tests weren't named in the feedback |

## Todo (agreed with the user 2026-12-20)

Each gets its own plan in `docs/superpowers/plans/` and a go-ahead before any code.

### 1. Add features to an app ABA built: done; two more real runs suggested

`/aba:feature` plans an addition, change, or removal on a finished app; plan and decisions in
`docs/superpowers/plans/2026-12-20-plan-11-features.md`. The user's rule, which applies to everything ABA
does: **planning is the only human step.** Planning shows what breaks; after `approve` the loop resolves the
rest itself, old tests included.

- [x] The engine adds items to a finished app (proven by hand on `aba_test3`: "delete a note", one round, $0.70).
- [x] Plan contract (`changes`, `removes`), baseline check, QA updating old tests, test review, report, skill.
- [x] Fresh-context review (1 Critical, 8 Important, 9 Minor), all fixed; the plan lists them.
- [x] The plan rules tried on a copy of `aba_test3`, whose state is from an older ABA: an undeclared edit is
      refused, a declared one is shown as today and after.
- [x] First real run, by the user on `aba_test3` (2026-12-20): "let notes be 500 characters". Nothing was needed
      after `approve`. One round, 4 agent calls, about $0.26, two and a half minutes; QA updated S5's old test,
      the test review agreed, 11/11 scenarios passed. Found: the updated test kept a name saying 280, as QA was
      told; the prompt now lets it rename a test whose scenario the plan changes.
- [ ] "Pin a note to the top" (changes stored data and S2's order; existing notes must survive).
- [ ] Remove something.

Out of scope for now: apps ABA didn't build (no spec, plan, or acceptance tests to start from).

### 2. Any database, chosen by the user

**Goal:** ABA doesn't care which database an app uses; planning asks the user.

Today only `postgres` and `redis` are accepted (`Service` in `aba/plan.py`), and `ServiceManager` in
`aba/runtime.py` has each one's image, volume, health check, credentials, and URL written into it.

- [ ] Ask in `/aba:plan`: which database, with a recommendation, and "none" or SQLite as real answers.
- [ ] Decide the design. Recommended: the plan describes a service generically (image, port, data folder,
      health command, environment, the URL variable the app reads), with ready-made presets for the common
      ones (Postgres, Redis, MySQL/MariaDB, MongoDB). A preset alone would keep ABA choosing for the user.
- [ ] Keep the security rules for any image: private network, no host ports, no new privileges, generated
      passwords never in the repo. Postgres's restricted `app` role has no generic equivalent; decide what a
      custom service gets instead, and say so in the security model (`docs/reference.md`).
- [ ] Command-line clients in the workbench: only Postgres's and Redis's are in the base image. Others go in
      the app's `aba/workbench.Dockerfile`.
- [ ] Plans already approved with `postgres` or `redis` must keep working unchanged.

## What ABA is

You plan an app with Claude and approve the plan. ABA then builds it with no human involved: a
Python driver runs Claude Code agents (coder → reviewer → QA, up to 3 rounds per item) on the Mac,
with every build and test command going through `docker exec` into a per-app workbench container.
Done means every acceptance scenario passes, in the workbench and in the packaged app. The design
doc has the full story and every decision.

## Progress

| Plan | Status | What it delivered |
|---|---|---|
| 1. Guardrails | Done, committed | Permission rules + `claude -p --restricted`; read-only protected paths in the workbench; break-out test suite (`tests/test_guardrails.py`) |
| 2. Orchestrator core | Done, committed | Plan model and approval hash, run state and transitions, hardened git, verification gates (ABA runs tests itself), observability, driver loop, crash-safe resume |
| 3. Runtime and roles | Done, committed | Workbench image, Postgres/Redis, Docker workbench with quiesce, session lifecycle, real role prompts, `run_plan`; first real end-to-end build passed twice |
| 4. Finishing and CLI | Done (end-to-end on Sonnet: 127 s, ~$0.33, final check passed first time) | Final pass (driver check: fresh checkout, suites, smoke, packaged compose run, gitleaks/Semgrep), compose allowlist, `REPORT.md`/`BLOCKED.md`, unblock, `aba` command (`run`/`start`/`approve`/`unblock`), notifications, Docker-outage resume, workbench limits, image pruning |
| 5. Plugin and planning skill | Done, committed; used for a real build on 2026-12-16 (`aba_test`, 8/8 scenarios) | Plugin manifests (`.claude-plugin/`), `/aba:plan` (`skills/plan/`: skill, adapted architecture method, runner templates), `aba check`, `CLAUDE.md`, README. Plan: `docs/superpowers/plans/2026-12-16-plan-5-plugin-and-planning.md` |
| 6. Install and doctor | Committed; manual tests passed | `scripts/install.sh`, `aba doctor`, `aba --version` |
| 7. Resume | Committed; manual tests passed | `/aba:resume`, `aba status`, shared `skills/plan/build.md` |
| 8. Security | Committed; the first real web build passed (`aba_test3`) | Reduced workbench privileges, safe report reads, credentials file permissions, Postgres `app` role |
| 9. Release prep | Committed; the GitHub repo is public | MIT license, public README, CI, plugin metadata |
| 10. Manual test fixes | Done, committed, reviewed | Discarding a step no longer crashes the build, git errors shown, scenario tags among several pytest parameters, honest CLI report, packaged app tested by IP address, failed tests named in the feedback. Plan: `docs/superpowers/plans/2026-12-20-plan-10-manual-test-fixes.md` |

Each finished plan is in `docs/superpowers/plans/`. Execution ledgers (every ruling made, every
deferred minor finding) are in `.superpowers/sdd/<plan>/progress.md` (git-ignored, local only).

## Decided 2026-12-16: open source, as a Claude Code plugin

- **License MIT. Mac-only for v1** (say so in the README).
- **This repo becomes a Claude Code plugin as well as the Python package.** The plugin adds the
  skills (manifest + `skills/`); the Python code stays where it is. Plugin skills are namespaced
  (`aba:<skill>`), so they don't clash with the user's personal skills.
- **Plan 5 moves here** from the `claude` repo. Nothing in the `claude` repo changes.
- **`plan-architecture` is copied into the plugin** (from `~/Desktop/current_programs/claude/skills/plan-architecture/`,
  with its `templates/adr-template.md`) so the plugin is self-contained. ABA's copy may diverge for
  ABA's needs (new apps only, fixed output paths); it is its own skill now, not a mirror.
- **`superpowers:brainstorming` is not copied** (third-party). `/aba:plan` runs its own short product
  interview and may use brainstorming when it is installed.
- **Install:** `/plugin install` gives the skills; `scripts/install.sh` installs the `aba` command
  (editable from a checkout; refuses to replace an editable install from a copy unless
  `--replace-editable`) and ends with `aba doctor`, which checks Docker Desktop, Compose 2.24+, and
  Claude Code's sign-in and names each fix. It installs nothing else. `/aba:plan` runs `aba doctor`
  and points at the script when `aba` is missing or a different version (Plan 6).
- **A `CLAUDE.md` for this repo** (none exists yet) says how to get set up (the install script) and
  how this repo is worked on. Note: a repo's `CLAUDE.md` loads only when Claude is opened in that
  repo, not for plugin users, so user-facing setup must also live in the skills and the README.
- **Security minors from Plan 3/4 are fixed before release** (done in Plan 8).
- **README and CLAUDE.md** are updated with how to use ABA as a plugin, as part of each step.

### The flow, with the plugin

1. **In Claude: `/aba:plan`.** Product interview → architecture (the copied `plan-architecture`,
   which stops for the user's choice) → work items and acceptance scenarios → the ABA files →
   `aba check` (a new command; it runs the same loader as `aba run`) until clean. Ends with a
   summary and one choice: type `approve` there, or use the terminal.
2. **Approve (the one human gate: "I approve this plan, proceed"), either way:**
   - in Claude, the user types the word `approve` (nothing else counts); the skill runs
     `aba approve . --yes --commit --by <git user>` and starts `aba run .` in the background of the
     session, then reports how it ended and helps with a block. Closing the session stops the
     build; `aba run .` resumes it. *Revised 2026-12-16 at the user's request*: the user wanted to
     approve and continue in the same session, without a list of commands.
   - in a terminal: `aba approve . --commit`, `aba run .`, walk away.
   The agents decide how to implement it.
3. **Later, or if blocked: `/aba:resume` in Claude** runs `aba status`, reports a finished build,
   helps with a block (`BLOCKED.md`, the round files, then `aba unblock`), and continues a stopped
   one in the background. A build started from `/aba:plan` gets the same help in that session.
4. **Done:** `aba start .`.

Approval stays the user's act: only the typed word `approve` counts, and ABA, not Claude, makes
the commits. A build started from the session dies with it (resume covers that). The agents ABA
starts get an allowlisted environment (`llm.child_environment`), so none of the session's Claude
variables reach them; confirm in the first real run from a session.

### Work list, in order

1. **Done (Plan 5).** Plugin manifests, `/aba:plan` with the copied `plan-architecture` (as
   `skills/plan/architecture.md`, not a second skill), `aba check`, and the acceptance-runner
   templates (Playwright for web and api, pytest `conftest.py` for cli). No Playwright version test:
   the coder and QA prompts already pin it. `prompts/` and `workbench/` moved into the package
   (`aba/prompts/`, `aba/workbench/`) so the non-editable `uv tool install` the skill suggests
   works; a test checks the wheel carries them.
2. **Done (Plan 7), reshaped as `/aba:resume`** plus `aba status`: picks up any build (from a
   terminal or a closed session); the run-and-watch steps live in `skills/plan/build.md`, shared
   with `/aba:plan`. Plan: `docs/superpowers/plans/2026-12-16-plan-7-resume.md`.
3. **Done (Plan 6).** `scripts/install.sh` (installs `aba`, editable from a checkout; offers the
   image build; ends with `aba doctor`) and `aba doctor [--build-image]` / `aba --version`.
   `/aba:plan` runs the doctor at the start (missing or mismatched `aba` → the install script) and
   before a build. Plan: `docs/superpowers/plans/2026-12-16-plan-6-install-and-doctor.md`.
4. **Done (Plan 8).** Security fixes (the Plan 3/4 security minors). Plan:
   `docs/superpowers/plans/2026-12-16-plan-8-security.md`.
5. **Done (Plan 9), apart from publishing.** MIT `LICENSE` (Drew D. Lenhart), plugin and package
   metadata pointing at `https://github.com/dlenhart/ABA`, README rewritten for strangers (badges,
   install from GitHub, "Usage and terms", "Security model"), CI (`.github/workflows/test.yml`,
   macOS), tracked `.DS_Store` files removed, gitleaks clean (the scanner test's fake key is now
   assembled at run time). `docs/superpowers/` stays public by the user's choice. Subscription only
   (the user's choice after the terms research; API-key support could come later). Plan:
   `docs/superpowers/plans/2026-12-16-plan-9-release-prep.md`.

   **Published 2026-12-20:** the user made the GitHub repo public. Optional: a plugin icon (`claude plugin validate .` notes it's missing).

### First real run from a session (2026-12-16, `~/Desktop/current_programs/aba_test`)

A wordcount CLI, planned with `/aba:plan` and built after `approve sonnet`: 8/8 scenarios, about 5
minutes, 15 agent calls, about $0.84. Agents started cleanly from inside the Claude session. I2 and
I3 each lost a round because QA's passing pytest tests lacked `[S<n>]` in their names; fixed in
`aba/prompts/qa.md` (exact forms) and the gate's feedback (`SCENARIO_TAG_HINT`).

Open ideas, not planned (recommended: leave both until real builds show a need):
- A final whole-app review against the spec, architecture, ADRs and `aba/decisions.md`
  (report-only or blocking).
- When QA's own tests are what failed, the next round still starts with the coder (a call that
  changes nothing). Letting QA retry its tests first would save it; a change to the round logic.
  Every round lost this way so far came from scenario tags, and Plan 10 fixed the latest cause. The web
  build lost none, so this may not be worth the added logic.

## Plan 5 contract (what `/aba:plan` must produce)

Until the skill exists, the user writes the plan files by hand: the README's "Building an app, step
by step", section 3, is the exact contract the skill must produce (files, `plan.yaml` shape, the
rules ABA enforces), so start Plan 5 from it.

Planning produces: the product
spec (`docs/product/spec.md`), work items and acceptance scenarios, `aba/plan.yaml` (schema in
`schema/plan.schema.json`), `aba/workbench.Dockerfile` (no FROM; only RUN, COPY --from, ADD, ARG,
ENV, WORKDIR, LABEL), the acceptance runner configuration directly under `tests/acceptance/`, and
the run commands (test commands write JUnit XML to `$ABA_REPORT_PATH`; the acceptance command is
self-contained and starts/stops the app). This repo's README and CLAUDE.md are updated with the change.

Plan 4 added to the contract (see "Required of Plan 5" in the design): `package: {service, port}`
for web/API plans; the acceptance runner uses `ABA_APP_URL` when set and then starts no app; the
packaging item can't have a scenario that needs Docker; the app's Dockerfile ends with a non-root
`USER`. The planning skill approves only when the user types `approve` (revised 2026-12-16).

Lesson from the Plan 4 end-to-end run: QA noted that the packaging work had no scenario covering it.
That is by design (QA has no Docker; the final pass tests packaging), but the planning skill should
say so in the item's description, so agents don't spend effort on it.

Backward compatibility: a Plan 3-era approved `web`/`api` plan without `package` no longer loads;
add `package` and re-approve (no real runs exist yet, so nothing is stranded).

## Deferred minors (from Plans 3 and 4)

Fixed 2026-12-20: `aba run` explains a protected-file stop instead of showing a traceback; a failed image
build notifies; `aba start` with Docker stopped is one line; a CLI's report names the compose service;
the final pass waits up to 60 s for the packaged app to listen; quiesce tells live processes from zombies
by state, not by an empty command line. The security ones were fixed in Plan 8.

Left as they are, on purpose:

- Postgres and Redis containers aren't quiesced: agents can't run programs in them (the `app` role).
- The base image is pinned by tag, not digest (the user's decision).
- The rest of the Plan 4 ledger's minors, none seen in a real build: no cleanup on SIGTERM/SIGHUP (the next
  run removes a leftover workbench or final stack), odd port forms in the published URL, and similar.

## How to run things

```
uv sync
uv run pytest                                                      # unit/integration tests
ABA_RUN_DOCKER_TESTS=1 uv run pytest tests/test_runtime_docker.py   # real Docker, no Claude
ABA_RUN_GUARDRAIL_TESTS=1 uv run pytest tests/test_guardrails.py    # real Claude (haiku); costs usage
ANTHROPIC_MODEL=sonnet ABA_RUN_END_TO_END=1 uv run pytest tests/test_end_to_end.py -v -s   # real build; costs usage
```

Using ABA on an app: see the README. Details: `docs/reference.md` (split from the README 2026-12-20).

## How this user works (keep doing this)

- **Plan first, confirm, then build.** Present the plan, call out the decisions worth checking, and
  wait for a go-ahead. Raise unexpected design issues before continuing.
- **Never commit.** The user reviews and commits after each plan. Staging is fine when asked.
- **Tests after implementation, not TDD.**
- **Build inline ("Native"), then one fresh-context review on Opus**; fix every Critical and
  Important finding in one pass, ledger the rulings, list deferred minors.
- **Ask before anything that spends Claude usage** (guardrail suite, end-to-end runs). Use Sonnet for
  end-to-end runs.
- **Keep the file count down.** One module per harness stage (`aba/<stage>.py`), tests mirror them
  (`tests/test_<module>.py`). Add code to existing modules; don't create new files without reason.
- **Use the agent harness engineering vocabulary** (context builder, LLM, policy gate, runtime,
  verify, accepted result, constraints, observability, feedback signals). See the design's
  Vocabulary section.
- Plain language in reports. Lead with the outcome; tables for results.
