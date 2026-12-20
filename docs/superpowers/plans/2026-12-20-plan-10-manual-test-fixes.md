# ABA Plan 10: Fixes From the Manual Tests — Implementation Plan

> **Status: built 2026-12-20, committed (`55bc299`).** See "What changed while building". The user's rules: **tests after implementation, never TDD; never commit.**

**Goal:** Fix what the 2026-12-20 manual tests found (tip calculator, `aba_test2`) before test 8, the first real web build.

**Architecture:** Small changes inside existing modules: `repository.py`, `verify.py`, `observability.py`, `cli.py`, and the QA prompt. No new modules, no change to the round logic.

## The fixes

| # | What happened | Fix |
|---|---|---|
| 1 | QA's reply had no status line, so ABA discarded the step. `git clean` failed and the whole build crashed | `discard_uncommitted_changes` leaves the mounted protected directories out of `git clean`. Suspected cause, not yet proven: ABA creates an empty `.claude/`, mounts it read-only in the workbench, then `git clean` tries to delete it |
| 2 | The crash was a traceback without git's own error text | A git failure raises an error that includes git's stderr; `aba run` prints it as a clear message, notifies, and exits with an error. The build stays resumable |
| 3 | 59 of 59 acceptance tests passed, but the round failed with "no test for scenario S8". pytest had joined several parameters into `[--percent-abc-allowed0-S8]`, and ABA only looks for `[S8]` | The acceptance gate also counts an id that is a whole `-`-separated part of a pytest name's final bracket. The QA prompt and `SCENARIO_TAG_HINT` say that several parameters are fine |
| 4 | `REPORT.md` says scenarios pass "in the packaged app" for a CLI whose table says `build only` | For a CLI, the first line says every scenario passes in the workbench and the packaged image builds |

## Calls made in this plan (check these)

- *(No longer applies; see "What changed while building".)* **A file planted in `.claude/` now stops the run.** Today `git clean` would delete it and the step would be retried. With the directory left out, the integrity check after the discard finds the file and stops the run. Agents are already barred from writing there twice over, so this should only happen when something is badly wrong.
- **Tag matching is wider, but not loose.** `S8` must be a whole part: `S80` doesn't count for `S8`. An app value that happens to be exactly `S8` in a test's parameters would count; the test must still be in the item's own folder.
- **The strict reply format stays.** An unreadable reply should be retried; fix 1 makes that work.
- **Not in this plan:** QA retrying its own tests before the coder. Fix 3 removes the only cause seen so far, so decide after test 8.

## What changed while building

- **Cause proven.** Against the old code the Docker test failed with `failed to remove docs/architecture: Permission denied`: Docker Desktop won't let the Mac delete a mounted folder.
- **Simpler than planned, so the first call above no longer applies.** Only *empty* protected folders are skipped. A planted file is still cleaned away, as before.
- **Resuming had the same bug.** `git stash --include-untracked` also deletes folders, and fails when a closed session left its workbench running. Same fix.
- **A second bug behind the first.** QA's tests are accepted into the integrity baseline before its reply is judged, so discarding them then looked like tampering and stopped the run. The guard now remembers the baseline from before the step (`accept_step_changes`, `return_to_step_start`). This also covers QA steps failed for permission denials or a test run that touches protected paths.

## Added from test 8 (`aba_test3`, the first real web build)

| # | What happened | Fix |
|---|---|---|
| 5 | The packaged app was tested at `http://web:3000`. Chromium forces HTTPS for the names `web` and `app`, so every page load failed and the build blocked | `ComposeStack.connect` returns the app container's IP address, and `ABA_APP_URL` uses it |
| 6 | The coder's feedback was only the end of the output, full of the app's database logs, so it misdiagnosed round 1 | Failed tests and their errors from the JUnit report come before the output, also when the command exits non-zero |

An app that only answers to certain host names must allow any; the coder's and reviewer's prompts say so.

## Fixed after the review (fresh-context review on Opus, 2026-12-20)

| Severity | Finding | Fix |
|---|---|---|
| Important | A protected folder holding only untracked files (QA's first tests, with nothing committed there) was still deleted whole, so the discard could still crash | The discard empties protected folders itself; git never deletes one |
| Important | Ids may contain `-`, so a test for `S1-empty` also counted for `S1` | Longer ids are matched first and used up; only the final bracket is split |
| Important | pytest's failure text starts with the test's source, so the error could be cut off | The report's `message` comes first, and the start and end are both kept |
| Minor | Unlimited failed-test names; slow regex on hostile names; a password cut in half escaping redaction; a traceback for git failures in `approve`/`unblock`; a link in place of a protected folder | Capped, regex replaced by splitting, cuts drop whole words, one-line message, links are never skipped |

The stash on resume no longer needs special paths: a leftover workbench is removed before recovery.

**Left as is, for the user:** `IntegrityViolation` (the deliberate stop when a protected path changed)
still shows a traceback from `aba run`. It was like that before this plan.

## Tests (after implementation)

- `test_repository.py`: a discard keeps an empty `.claude/` and removes other untracked files; a git failure carries git's stderr.
- `test_orchestrator.py`: an unreadable QA reply fails the step, and the build goes on.
- `test_verify.py`: `[a-b-S8]` counts for S8; `[a-S80]` doesn't; a `[S8]` title still does.
- `test_observability.py` and `test_cli.py`: the CLI report wording; a git failure prints a message, not a traceback.
- `test_runtime_docker.py` (real Docker, no Claude): discard a step while the workbench is running, with `.claude/` mounted. Run it against the old code too: that proves or rules out the suspected cause. **If the old code passes, stop and discuss** before calling the crash fixed.

Then the full fast suite and the Docker suite. Update `README.md` where it describes tags or the report, and `HANDOFF.md`.
