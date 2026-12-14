# ABA: where things stand (handoff for the next session)

Updated 2026-12-14, after Plan 4 was implemented (not yet committed: the user reviews and commits).
Read this first, then the design: `docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md`.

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
| 4. Finishing and CLI | Done, awaiting the user's commit | Final pass (driver check: fresh checkout, suites, smoke, packaged compose run, gitleaks/Semgrep), compose allowlist, `REPORT.md`/`BLOCKED.md`, unblock, `aba` command (`run`/`start`/`approve`/`unblock`), notifications, Docker-outage resume, workbench limits, image pruning |
| 5. Planning skill (in the `claude` repo) | Not started | See below |

Each finished plan is in `docs/superpowers/plans/`. Execution ledgers (every ruling made, every
deferred minor finding) are in `.superpowers/sdd/<plan>/progress.md` (git-ignored, local only).

## Then: Plan 5 (planning, in `~/Desktop/current_programs/claude`)

Extend `plan-architecture` (or add a skill in front of it) so planning also produces: the product
spec (`docs/product/spec.md`), work items and acceptance scenarios, `aba/plan.yaml` (schema in
`schema/plan.schema.json`), `aba/workbench.Dockerfile` (no FROM; only RUN, COPY --from, ADD, ARG,
ENV, WORKDIR, LABEL), the acceptance runner configuration directly under `tests/acceptance/`, and
the run commands (test commands write JUnit XML to `$ABA_REPORT_PATH`; the acceptance command is
self-contained and starts/stops the app). That repo's README must be updated with the change.

Plan 4 added to the contract (see "Required of Plan 5" in the design): `package: {service, port}`
for web/API plans; the acceptance runner uses `ABA_APP_URL` when set and then starts no app; the
packaging item can't have a scenario that needs Docker; the app's Dockerfile ends with a non-root
`USER`. Consider having the planning skill finish with `aba approve <repo> --yes --by <user>` instead
of writing the approval block itself.

Backward compatibility: a Plan 3-era approved `web`/`api` plan without `package` no longer loads;
add `package` and re-approve (no real runs exist yet, so nothing is stranded).

## Still-open deferred minors (from Plans 3 and 4)

See the Plan 4 ledger for the full list. From Plan 3: quiesce can miss live processes with an empty
cmdline; no `--cap-drop`/`no-new-privileges` on the workbench; `read_report` follows host symlinks;
credentials file briefly 0644 before chmod; Postgres user is superuser; services never quiesced;
base image pinned by tag, not digest.

## How to run things

```
uv sync
uv run pytest                                                      # unit/integration tests
ABA_RUN_DOCKER_TESTS=1 uv run pytest tests/test_runtime_docker.py   # real Docker, no Claude
ABA_RUN_GUARDRAIL_TESTS=1 uv run pytest tests/test_guardrails.py    # real Claude (haiku); costs usage
ANTHROPIC_MODEL=sonnet ABA_RUN_END_TO_END=1 uv run pytest tests/test_end_to_end.py -v -s   # real build; costs usage
```

A run starts with `uv run aba run <repo>` (or `aba run <repo>` after `uv tool install --editable .`).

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
