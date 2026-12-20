# ABA: where things stand (handoff for the next session)

Updated 2026-12-20. ABA is going open source as a Claude Code plugin; see "Decided 2026-12-16" below.
Plan 4 was finished 2026-12-14 (reviewed, fixed, end-to-end passed).
Read this first, then the design: `docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md`.

**Next: the user reviews and commits Plan 10, then publishes** (see "Left for the user to publish").
Suggested first: a fresh-context review of Plan 10, which touches crash recovery and the integrity check.

**The manual test plan (`docs/superpowers/TEST-PLAN.md`) was finished 2026-12-20; the user is happy with
the results.** Three things it didn't show: a first-time workbench image build (test 3 reused an image),
the fixed discard path in a live build (the Docker and unit tests cover it), and a blocked item's
`/aba:resume`. The two builds:

| App | Result | Cost | What it found (fixed in Plan 10) |
|---|---|---|---|
| `aba_test2`, tip calculator (CLI) | 9/9 scenarios; crashed once, resumed; I3 took 3 rounds | about $2.06 | Discarding a step crashed the build; a scenario tag among several pytest parameters wasn't counted |
| `aba_test3`, notes (web, Postgres) | 8/8, also packaged; I1 to I3 in one round each; `final` blocked once | about $2.51 | Chromium forces HTTPS for the host name `web`; failed tests weren't named in the feedback |

Reported, not checked yet: after an unblock, `REPORT.md`'s run summary still shows `final` as
`needs_human`, although its items table says `done`.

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
| 9. Release prep | Committed; publishing left to the user | MIT license, public README, CI, plugin metadata |
| 10. Manual test fixes | Built 2026-12-20, uncommitted | Discarding a step no longer crashes the build, git errors shown, scenario tags among several pytest parameters, honest CLI report, packaged app tested by IP address, failed tests named in the feedback. Plan: `docs/superpowers/plans/2026-12-20-plan-10-manual-test-fixes.md` |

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

   **Left for the user to publish:** make the GitHub repo public if it isn't yet (the remote already
   uses the `ABA` name and `main` is pushed), then check the README renders and the tests badge turns green after the
   first CI run. Optional: a plugin icon (`claude plugin validate .` notes it's missing).

### First real run from a session (2026-12-16, `~/Desktop/current_programs/aba_test`)

A wordcount CLI, planned with `/aba:plan` and built after `approve sonnet`: 8/8 scenarios, about 5
minutes, 15 agent calls, about $0.84. Agents started cleanly from inside the Claude session. I2 and
I3 each lost a round because QA's passing pytest tests lacked `[S<n>]` in their names; fixed in
`aba/prompts/qa.md` (exact forms) and the gate's feedback (`SCENARIO_TAG_HINT`).

Open, for the user to ponder:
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

## Still-open deferred minors (from Plans 3 and 4)

The security ones (no `--cap-drop`/`no-new-privileges`, `read_report` following host symlinks, the
credentials file briefly 0644, the Postgres superuser) are fixed (Plan 8). From Plan 3,
only these remain: quiesce can miss live processes with an empty cmdline; services never quiesced;
base image pinned by tag, not digest (left as is, by the user's decision).

See the Plan 4 ledger for the full list. From Plan 4, the ones a user might notice first: REPORT.md
prints a literal `<service>` for a CLI plan without `package`;
a failed image build (can take an hour) sends no notification; there's no readiness wait before
packaged acceptance (an app without a compose `healthcheck` may be tested before it listens).

## How to run things

```
uv sync
uv run pytest                                                      # unit/integration tests
ABA_RUN_DOCKER_TESTS=1 uv run pytest tests/test_runtime_docker.py   # real Docker, no Claude
ABA_RUN_GUARDRAIL_TESTS=1 uv run pytest tests/test_guardrails.py    # real Claude (haiku); costs usage
ANTHROPIC_MODEL=sonnet ABA_RUN_END_TO_END=1 uv run pytest tests/test_end_to_end.py -v -s   # real build; costs usage
```

Using ABA on an app: see the README's "Building an app, step by step".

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
