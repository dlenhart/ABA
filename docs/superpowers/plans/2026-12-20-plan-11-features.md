# ABA Plan 11: Add a Feature to a Finished App — Implementation Plan

> **Status: built and reviewed 2026-12-20; first real run passed the same day.** The user's rules: **tests after implementation, never TDD; never commit.**

**Goal:** In a finished ABA app, the user types `/aba:feature <what they want>`, answers questions about the feature only, sees **what it will change or could break before approving**, types `approve`, and ABA builds it.

**Why it's feasible:** the engine already builds items added to a finished plan (proven on `aba_test3`, 2026-12-20: one round, about $0.70). What's missing is the planning, and any way to change what the app already does.

## What the user sees

Before asking for approval, `/aba:feature` shows an impact table, for example for "let notes be 500 characters":

| | What | Today | After |
|---|---|---|---|
| **Changes** | S5: the longest note | 280 characters | 500 characters |
| **At risk** | S1, S2: their tests find the Add button by name | | Must keep passing; the plan says how |
| **Data** | Existing notes | | Nothing to convert |
| **Not affected** | S3, S4, S6 to S11 | | |

Every row under **Changes** needs the user's yes, one question at a time, before `approve` is offered.

## The rule: people plan, the loop resolves

The user's requirement (2026-12-20): **planning is the only human step.** Planning warns about what will
change or break; once approved, the loop sorts everything else out, old tests included. A block stays
possible only for what no agent can supply (a secret, a paid service) or after every round is used up.

| When | What can go wrong | What happens |
|---|---|---|
| Planning | The feature changes what the app does today | Claude shows it in the impact table, and the user says yes or no |
| `aba check`, `approve`, `run` | The plan alters or drops a finished scenario without saying so | Refused, with the line to add. `aba approve` prints every declared change |
| Before the first agent call | The app already fails its own tests (hand edits) | Baseline check; the failures go to the coder to fix as part of round 1 |
| During the build | An old test is outdated by the feature, foreseen or not | QA updates it. A separate test review judges the update |
| During the build | An old test fails because the feature broke something | QA fails the round and the coder fixes the app |
| During the build | Only QA's tests are at fault (a missing tag, a test that disappeared) | QA tries again at once; no coder call, no round used |

## Design

### 1. Plan contract (`aba/plan.py`)

```yaml
  - id: I5
    title: Allow longer notes
    changes: [S5]        # finished scenarios whose expected result this item changes
    acceptance: []       # may be empty when `changes` isn't
    depends_on: [I4]
```

`removes: [S9]` works the same way for a feature that goes away (see call 4).

The scenario's text is edited in place and keeps its id and owner. The owner must be an item this one
depends on. ABA compares with what it recorded in `aba/state.json` as each item finished, so finished work
can't be altered or dropped silently. Approved plans without `changes` stay valid.

### 2. Old tests (`aba/verify.py`, `aba/orchestrator.py`, `aba/prompts/`)

- QA may edit the test folders of finished items, only for tests the current item makes outdated.
- Every test that existed before must still exist by name, unless it is tagged with a scenario in `changes` or `removes`.
- When QA changed an old test, a **test review** follows: a fresh reviewer sees only that diff and answers
  two questions. Does the approved feature really require it? Does the test still check as much? A no sends
  the item to another round with the reasons.
- This applies to new apps too: a later item can make an earlier item's test outdated there as well.

### 3. Starting a feature (`aba/orchestrator.py`, `aba/run_state.py`)

New items on a finished app start a new run id, so calls, cost, and the report cover this feature. The
baseline check then runs on a fresh checkout, with no agent, and records the names of the existing tests.

### 4. `REPORT.md`

Starts with "Added in this build": the new items, the finished scenarios they changed, and the old tests that
were updated, with the diff to read.

### 5. `/aba:feature` (`skills/feature/SKILL.md`)

Tools check; only a finished ABA app; read the spec, architecture (accepted risks and "revisit when" notes
too), code, every acceptance test, and any commits made by hand since the last build; interview about the
feature only; impact table, with a yes for each change; update the planning files; `aba check`; then the same
`approve` hand-over as `/aba:plan`.

**Data:** the workbench database keeps rows from earlier builds, in the old table shape. A feature that
changes the shape must say how existing data is converted, and have a scenario where old data is still there.

## Found in review and fixed

| Severity | Finding | Fix |
|---|---|---|
| Critical | A broken plan committed along with run state kept `check`, `approve`, and `run` refusing after it was fixed | What was built is recorded in the run state, not read from git history |
| Important | That comparison also missed changes that were committed but never built | Same fix |
| Important | Editing a finished item's `changes` or `removes` went unnoticed | Refused |
| Important | QA's rejected tests and ordinary step failures were counted together and could block | Counted apart |
| Important | Removing a feature could get stuck on an untagged old test | Such a test may go; the test review judges |
| Important | A changed scenario could finish with its old test untouched | QA is asked once, then the test review decides |
| Important | Items added while a feature was blocked were missing from the report | They join it |
| Important | QA was told to delete files, which it can't | Told to empty them |
| Important | "Today" and "after" could read the same when only the steps changed | Every changed part is shown |
| Minor | A refused test diff reported as accepted; crash windows around archiving; a check that couldn't run blamed on the app; `.gitattributes` hiding a test diff; contradictory plans; unreadable state | Fixed |

Left as they are: the final item's coder can't change tests, so an old test that fails only in the packaged
run can still block; and a `.gitattributes` can hide code from the ordinary reviewer's diff (it could before
this plan; marked with a TODO).

## Calls made in this plan (check these)

1. **A separate command** rather than `/aba:plan` noticing a finished app. Clearer to ask for, and planning a change is a different conversation. Cost: one more skill.
2. **Edit the scenario in place** rather than retire S5 and add S12. The plan keeps describing the app as it is, and history is in git. Cost: QA needs access to an older folder, hence the rules in section 2.
3. **The baseline check always runs**, even with no hand-made commits. It costs a few minutes and no Claude usage, and it supplies the list of test names.
   Hand edits that change behavior on purpose are asked about in planning, so the coder doesn't undo them.
4. **Removing a feature is included** (the user's request, 2026-12-20). A new item lists the old scenarios under `removes`. They stay in the plan as history, but stop being required once that item is reached, and QA deletes their tests. The item needs a scenario of its own showing the feature is gone. Planning asks whether its stored data is kept or deleted.
5. **Only apps ABA built.** Others have no scenarios or tests to protect them.

## Tests (after implementation)

- Unit: the `changes` rules; an undeclared edit or drop is refused by check, approve, and run; QA's folder access; a disappeared test goes back to QA; the test review's pass and fail paths; a failing baseline reaches the coder; new run id and report; an old plan without `changes` still loads.
- Plugin: the new skill's links, tools, and shared file.
- By the user, on `aba_test3`, about $1 each on Sonnet:
  1. "Let notes be 500 characters": the change path, S5.
  2. "Pin a note to the top": changes the table and S2's order, with existing notes kept.

## Order of work

1. `changes`, and the rules in check, approve, and run. 2. Baseline check and new run id. 3. QA's access, the name rule, and the prompts. 4. Report. 5. The skill, README, and handoff. One fresh-context review at the end.
