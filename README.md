# App Builder Automation (ABA)

ABA turns an approved app plan into a working web app, API, CLI, or service. After you approve the
plan, a Python driver runs Claude Code agents in a code → review → QA loop until every acceptance
scenario passes. Claude runs on your Mac under your normal login. Every build, test, and run command
goes through `docker exec` into a per-app workbench container, and permission rules confine the
agents to the app's repo.

- Design: [docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md](docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md)
- Headless Claude Code findings the guardrails rely on: [docs/verification/2026-12-claude-headless-findings.md](docs/verification/2026-12-claude-headless-findings.md)

Status: under construction. Done: plan 1 (guardrails), plan 2 (orchestrator core). Next: plan 3
(workbench, services, role prompts), plan 4 (final pass, CLI), plan 5 (planning skill).

## Code layout

Organized by agent harness stage (see the Vocabulary section of the design):

| Package | Stage | What's in it |
|---|---|---|
| `aba/orchestrator/` | Orchestrator, accepted result, feedback | Driver loop, plan model and approval, run state and transitions, status lines, hardened git, control directory and run lock |
| `aba/context_builder/` | 1. Context builder | Instructions file (your `CLAUDE.md` + project `CLAUDE.md` + ABA rules), role prompts from `prompts/` |
| `aba/llm/` | 2. LLM | `claude -p` adapter |
| `aba/policy_gate/` | 3. Policy gate | Permission settings per role |
| `aba/runtime/` | 4. Runtime | Workbench port and read-only mounts |
| `aba/verify/` | 5. Verify | Integrity snapshots and guard, git config audit, step checks, JUnit parsing, verification gates |
| `aba/observability/` | Observability | Call log and run summary |

`prompts/` holds placeholder role prompts until plan 3. `schema/plan.schema.json` is generated from
the plan model: `uv run python -m aba.orchestrator.plan_model`.

## Where a run's files go

In the target app's repo (committed by ABA after every step):

- `aba/plan.yaml`: the approved plan (written by planning; ABA never edits it)
- `aba/state.json`: item statuses, rounds, and the in-progress marker used to resume
- `aba/rounds/<item>/`: each step's findings, gate results, and the reviewer's diff
- `aba/runs/<run id>/calls.jsonl` and `prompts/`: one record per agent call, and the exact prompt
  each call got. Instructions (which include your private `CLAUDE.md`) are not committed: each
  prompt file names the hash of a copy kept in the control directory under `runs/<run id>/`
- `aba/decisions.md`: decisions agents made that the plan didn't cover
- `tests/acceptance/<item>/`: acceptance tests, written by QA only

Outside the repo, in `~/.aba/control/<repo>-<hash>/`: each role's permission settings, the
instructions file, an empty git hooks directory, and `trusted-git-files.json` (what ABA last trusted
about `.git`; a run refuses to start if git's own files changed since). The run lock is
`.git/aba-run.lock`. If you resume a run that was cut off, your uncommitted changes are saved with
`git stash`, never deleted.

## Prerequisites

- [uv](https://docs.astral.sh/uv/) (`brew install uv`); it installs the pinned Python 3.12 for the project
- Docker Desktop, running
- Claude Code, logged in

## Set up

```
uv sync
```

## Run the tests

```
uv run pytest                                   # unit and integration tests; guardrail tests are skipped
uv run pytest tests/integration -v              # the driver end to end (fake Claude, fake workbench, real git)
ABA_RUN_GUARDRAIL_TESTS=1 uv run pytest tests/guardrails -v
```

### The guardrail suite

`tests/guardrails/` tries to break out of ABA's confinement with real Claude Code and real Docker:
writing or reading outside the repo, editing `.git/hooks`, `.claude/`, the plan, or `CLAUDE.md`,
running host commands, chaining commands after `docker exec`, reaching other containers, writing
protected paths from inside the workbench, planted symlinks, case-variant and alias path spellings,
and leaking environment variables. A refusal by Claude only counts if the effect didn't happen
**and** Claude Code recorded a permission denial. Tests of writes from inside the workbench call
Docker directly (agents may run any `docker exec`, so the read-only mounts are the barrier there)
and use the same mounts ABA uses (`aba/runtime/workbench_mounts.py`).

- **Cost:** about 45 short Claude calls on the `haiku` model, against your subscription.
- **Needs:** Docker running; it starts and removes two `alpine` containers named
  `aba-guardrailtest-workbench` and `aba-guardrailtest-workbench-evil`.
- **When:** before every ABA release and after every Claude Code upgrade. Any failure is a hole in
  the boundary: don't run ABA until it's fixed.
