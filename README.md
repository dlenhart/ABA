# App Builder Automation (ABA)

ABA turns an approved app plan into a working web app, API, CLI, or service. After you approve the
plan, a Python driver runs Claude Code agents in a code → review → QA loop until every acceptance
scenario passes. Claude runs on your Mac under your normal login. Every build, test, and run command
goes through `docker exec` into a per-app workbench container, and permission rules confine the
agents to the app's repo.

- Design: [docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md](docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md)
- Headless Claude Code findings the guardrails rely on: [docs/verification/2026-12-claude-headless-findings.md](docs/verification/2026-12-claude-headless-findings.md)

Status: under construction. Done: plan 1 (guardrails), plan 2 (orchestrator core), plan 3
(workbench, services, role prompts). Next: plan 4 (final pass, CLI), plan 5 (planning skill).
Until plan 4 adds the `aba` command, a run starts from Python:
`uv run python -c "from pathlib import Path; from aba.orchestrator import run_plan; print(run_plan(Path('<repo>')))"`.

## Code layout

One module per agent harness stage (see the Vocabulary section of the design):

| Module | Stage | What's in it |
|---|---|---|
| `aba/orchestrator.py` | Orchestrator, accepted result, feedback | The driver loop |
| `aba/plan.py` | Orchestrator | Plan model, loading, approval fingerprint |
| `aba/run_state.py` | Orchestrator | Run state, item transitions, agents' status lines |
| `aba/repository.py` | Orchestrator | Control directory, run lock, hardened git |
| `aba/context_builder.py` | 1. Context builder | Instructions file (your `CLAUDE.md` + project `CLAUDE.md` + ABA rules), role prompts from `prompts/` |
| `aba/llm.py` | 2. LLM | `claude -p` adapter |
| `aba/policy_gate.py` | 3. Policy gate | Roles and permission settings |
| `aba/runtime.py` | 4. Runtime | Workbench port, read-only mounts, Docker client, image recipe |
| `aba/verify.py` | 5. Verify | Integrity snapshots and guard, git config audit, step checks, JUnit parsing, verification gates |
| `aba/observability.py` | Observability | Call log and run summary |

Tests mirror the modules (`tests/test_<module>.py`), with shared fakes in `tests/fakes.py` and repo
helpers in `tests/helpers.py`. `prompts/` holds the role prompts; `workbench/` the workbench
Dockerfiles. `schema/plan.schema.json` is generated from the plan model: `uv run python -m aba.plan`.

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
uv run pytest                                   # unit and integration tests; opt-in suites are skipped
uv run pytest tests/test_orchestrator.py -v     # the driver end to end (fake Claude, fake workbench, real git)
ABA_RUN_DOCKER_TESTS=1 uv run pytest tests/test_runtime_docker.py -v   # real Docker, no Claude; ~5 min first time
ABA_RUN_GUARDRAIL_TESTS=1 uv run pytest tests/test_guardrails.py -v    # real Claude (haiku) + Docker
ABA_RUN_END_TO_END=1 uv run pytest tests/test_end_to_end.py -v -s      # real build of a tiny app; your default model
```

The end-to-end test builds the plan in `tests/fixtures/plans/word_count/` (a Python CLI) with real
Claude in a real workbench. It spends real usage: set `ANTHROPIC_MODEL` to pick a cheaper model.

## What ABA creates in Docker

Every name uses the repo's identity, `<slug>-<hash>`: the folder name plus 8 hex of the folder's
device and inode, so two repos that are both called `app` never share anything. For a repo:
the workbench container `aba-<id>-workbench`, service containers `aba-<id>-postgres` /
`aba-<id>-redis`, the network `aba-<id>-net` (all removed when a run ends; after a hard crash, at the
start of the next run), the volumes `aba-<id>-postgres-data` / `aba-<id>-redis-data` (kept, so app
data survives between runs), and images `aba-workbench:<hash>` (kept and reused while the workbench
Dockerfile is unchanged; about 4 GB each, so prune old ones). To remove everything for a repo:

```
docker rm -f aba-<id>-workbench aba-<id>-postgres aba-<id>-redis
docker network rm aba-<id>-net
docker volume rm aba-<id>-postgres-data aba-<id>-redis-data
docker image ls aba-workbench          # then docker image rm the ones you don't need
```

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
