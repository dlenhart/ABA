# Working on ABA

ABA is two things in one repo: a Python package (the `aba` command and the build pipeline, in
`aba/`) and a Claude Code plugin (`.claude-plugin/`, `skills/`) whose `/aba:plan` skill writes the
plans ABA builds. `README.md` explains both; read it first.

## Getting set up

- Prerequisites: uv (`brew install uv`), Docker Desktop with Compose 2.24 or newer, Claude Code
  signed in. macOS only for now.
- `scripts/install.sh` installs `aba` (editable from this checkout) and ends with `aba doctor`,
  which checks the rest and names the fix for anything missing. `uv sync` sets up the tests.
- When something is missing, run `aba doctor` and give the user the exact fix it names (or ask
  them to run `scripts/install.sh`); don't work around it.
- To load the plugin from this checkout: `claude --plugin-dir <this folder>`, and `/reload-plugins`
  after editing a skill.

## How this repo is worked on

- **Plan first, then build.** Write the plan in `docs/superpowers/plans/`, call out the decisions
  worth checking, and wait for a go-ahead. Raise unexpected design issues before continuing.
- **Never commit.** The user reviews and commits.
- **Tests after implementation, not TDD.**
- **Keep the file count down.** One module per harness stage (`aba/<stage>.py`); tests mirror them
  (`tests/test_<module>.py`). Add to existing modules; don't create files without a reason.
- **Use the harness vocabulary** (context builder, LLM, policy gate, runtime, verify, accepted
  result, constraints, observability, feedback signals); see the design's Vocabulary section.
- **Plain language** in anything a user reads: lead with the outcome, tables for results.
- **Update the docs with every change** to what ABA does or how it's used: `README.md` is the short, friendly
  guide for newcomers (plain words, one command per block, no dense paragraphs), and `docs/reference.md`
  holds the details. Update this file when
  how the repo is worked on changes. `docs/superpowers/HANDOFF.md` holds where things stand.

## Tests

```
uv run pytest                                                       # fast; no Docker, no Claude
ABA_RUN_DOCKER_TESTS=1 uv run pytest tests/test_runtime_docker.py   # real Docker, no Claude
ABA_RUN_GUARDRAIL_TESTS=1 uv run pytest tests/test_guardrails.py    # real Claude (haiku): spends usage
ANTHROPIC_MODEL=sonnet ABA_RUN_END_TO_END=1 uv run pytest tests/test_end_to_end.py -v -s   # real build: spends usage
claude plugin validate .                                            # the plugin's manifests and skills
```

Ask the user before running anything that spends Claude usage, and use Sonnet for end-to-end runs.

## The plugin

- `skills/plan/` is `/aba:plan`. `architecture.md` is the architecture method it follows, adapted
  from the `plan-architecture` skill and maintained here on its own. `templates/` holds the
  acceptance runner configurations the skill fills in; every `{{PLACEHOLDER}}` in them must be
  documented in `SKILL.md` (a test checks). `build.md` is how a build is started and watched,
  shared with `skills/feature/` (`/aba:feature`) and `skills/resume/` (`/aba:resume`): change it in one place.
- `skills/plan/databases.md` is how the user's database is chosen and described, shared by `/aba:plan` and
  `/aba:feature`. Each recipe in it is started by `tests/test_runtime_docker.py`: a new recipe needs a client and
  queries there, and a place in the list in `tests/test_plugin.py`.
- The list of commands people see is `HELP_TEXT` in `aba/cli.py`, shown by `aba help` and `/aba:help`. A test checks
  that it names every command and skill.
- Skill text refers to plugin files as `${CLAUDE_PLUGIN_ROOT}/...` or by relative link: plugin
  files are copied to Claude's plugin cache on install, so never use a path into this checkout.
- `plugin.json`'s version matches `pyproject.toml`'s (a test checks): the skills and the `aba`
  command they call are released together.
- The plan contract the skill writes to is `aba/plan.py` (model and rules) plus `aba check`
  (`check_plan_files` in `aba/verify.py`). Change the contract there, then the skill and `docs/reference.md`.
