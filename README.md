# App Builder Automation (ABA)

ABA turns an approved app plan into a working web app, API, CLI, or service. After you approve the
plan, a Python driver runs Claude Code agents in a code → review → QA loop until every acceptance
scenario passes. Claude runs on your Mac under your normal login. Every build, test, and run command
goes through `docker exec` into a per-app workbench container, and permission rules confine the
agents to the app's repo.

- Design: [docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md](docs/superpowers/specs/2026-12-14-autonomous-build-pipeline-design.md)
- Headless Claude Code findings the guardrails rely on: [docs/verification/2026-12-claude-headless-findings.md](docs/verification/2026-12-claude-headless-findings.md)

Status: under construction (plan 1 of 5, guardrails, done).

The code is organized by agent harness stage: `aba/llm/` (stage 2), `aba/policy_gate/` (3),
`aba/runtime/` (4), `aba/verify/` (5). See the Vocabulary section of the design.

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
uv run pytest                                   # unit tests; guardrail tests are skipped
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
