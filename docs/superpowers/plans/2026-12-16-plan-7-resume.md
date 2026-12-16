# ABA Plan 7: `/aba:resume` and `aba status` — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (Native, then one fresh review on Opus). The user's rules: **tests after implementation, never TDD; never commit.**

**Goal:** Pick up any build from Claude (one started in a terminal, or one whose session closed): say where it stands, report a finished one, help with a block, and continue a stopped one in the background, the way `/aba:plan` step 7 does.

**Architecture:** A read-only `aba status <repo>` reports where a build stands from what ABA already records (`aba/state.json`, the approval, the run lock, `REPORT.md` / `BLOCKED.md`), so the skill reads a fact instead of guessing from files. The "run and watch a build" part of `/aba:plan` step 7 moves to `skills/plan/build.md`, read by both skills, so it is written once.

**Spec:** `docs/superpowers/HANDOFF.md` work list item 2 (reshaped 2026-12-16), "The flow, with the plugin".

## Calls made in this plan (check these)

- **`aba status` is a command, not skill prose.** The rules for "where does this build stand" (a step cut off, the final pass, a block after an unblock) live in `run_state.py`; reading them in Python keeps the skill from re-deriving them, and the command is useful in a terminal too.
- **Exit codes:** `0` done, `2` blocked, `1` anything else (not approved, not started, stopped, running now), matching `aba run`'s `0`/`2`.
- **"Continue the build?" takes a plain yes.** Continuing isn't approval: the plan is already approved (ABA refuses an unapproved or changed plan by itself). Only `/aba:plan`'s approval needs the literal word `approve`.
- **A build running right now (in a terminal) isn't watched.** The session didn't start it, so it can't be notified when it ends; `/aba:resume` says it's running and to run `/aba:resume` again later.

## Review Focus

1. A step cut off mid-run (`in_progress` set): status says so, and continuing resumes it.
2. A build running now (run lock held): never start a second `aba run`.
3. Plan changed since approval: status says re-approve, and `/aba:resume` sends the user to `/aba:plan`'s hand-over (or `aba approve`), never approves itself.
4. No `aba/state.json` yet but approved: "not started", and continuing starts the build.

---

### Task 1: `aba status`

**Files:** Modify `aba/observability.py` (status text), `aba/repository.py` (`is_run_active(repo_root) -> bool`: tries the run lock without waiting), `aba/cli.py`. Test: `tests/test_observability.py`, `tests/test_repository.py`, `tests/test_cli.py`.

- [ ] **Step 1:** `BuildStatus(StrEnum)`: `NOT_APPROVED`, `CHANGED_SINCE_APPROVAL`, `NOT_STARTED`, `RUNNING`, `CUT_OFF`, `BLOCKED`, `STOPPED`, `DONE`. `describe_build_status(repo_root: Path, is_running: bool) -> tuple[BuildStatus, str]` in `observability.py`: the status, and plain text with one line per item (`I1 done`, `I2 blocked: round limit`, `final pending`), the next step, and which of `aba/REPORT.md` / `aba/BLOCKED.md` exist. Order of precedence: running, approval problems, no state, blocked, cut off (`in_progress`), done (every item and `final` done), stopped.
- [ ] **Step 2:** `aba status <repo>`: prints the text; exit `0` done, `2` blocked, `1` otherwise. No lock is taken (it only reads).
- [ ] **Step 3: Tests.** One `describe_build_status` test per status, built with `new_run_state`/`apply_outcome` on the valid plan fixture; `is_run_active` true while a `RunLock` is held and false after; CLI exit codes for done, blocked, not approved.

### Task 2: `/aba:resume` and the shared build steps

**Files:** Create `skills/resume/SKILL.md`, `skills/plan/build.md`. Modify `skills/plan/SKILL.md` (step 7 points at `build.md`). Test: `tests/test_plugin.py`.

- [ ] **Step 1: `skills/plan/build.md`** ("Run and watch a build"): `aba doctor` must pass; start `aba run .` (with `ANTHROPIC_MODEL=<model>` if named) in the background; don't poll; on the user's question read `aba status .`; when it ends, act on the exit code (today's step-7 table, moved here verbatim); a closed session stops the build and `/aba:resume` continues it.
- [ ] **Step 2: `/aba:plan` step 7** keeps approval (doctor, `aba approve . --yes --commit`) and then says: follow [build.md](build.md).
- [ ] **Step 3: `skills/resume/SKILL.md`** (`name: resume`; description: pick up an ABA build in this repo: report it, help with a block, or continue it; use when the user types /aba:resume or asks how an ABA build went). Run `aba doctor` (missing or mismatched `aba` → the install script, as in `/aba:plan`); run `aba status .`; then per status: done → summarize `REPORT.md` and give `aba start .`; blocked → summarize `BLOCKED.md`, help decide, `aba unblock . <item>`, then follow `${CLAUDE_PLUGIN_ROOT}/skills/plan/build.md`; cut off / stopped / not started → ask whether to continue (a plain yes is enough), then `build.md`; running → say so and stop; not approved / changed → send them to `/aba:plan`'s hand-over or `aba approve . --commit`, approving nothing. `allowed-tools`: `aba doctor`, `aba status`, `aba run`, `aba unblock`, `git log`.
- [ ] **Step 4: Tests.** Extend `test_skill_links_resolve` to every `skills/*/` file; assert `skills/resume/SKILL.md` names `${CLAUDE_PLUGIN_ROOT}/skills/plan/build.md` and that file exists; `claude plugin validate .` lists `aba:resume`.

### Task 3: Docs

- [ ] README (the `/aba:resume` skill, `aba status` in Commands, "It stopped with" table mentions `/aba:resume`), CLAUDE.md (plugin layout: two skills, `build.md` shared), HANDOFF (item 2 done). `uv run pytest -q`, `claude plugin validate .`.

## Verification by the user (manual, in the final testing session)

In `aba_test` (already built): `aba status .` says done; `/aba:resume` summarizes the report. Then edit `docs/product/spec.md`, and `/aba:resume` says the plan changed and doesn't approve.
