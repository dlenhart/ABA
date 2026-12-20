---
name: feature
description: Plans a change to an app ABA has already built - a new feature, a change to how something works, or removing something - shows what it would change or break, and builds it after approval. Use when the user types /aba:feature, or wants to add to, change, or remove something from a finished ABA app. Not for new apps (/aba:plan) or codebases ABA didn't build.
argument-hint: "[what to add, change, or remove]"
allowed-tools: Bash(aba doctor:*) Bash(aba check:*) Bash(aba approve:*) Bash(aba run:*) Bash(aba status:*) Bash(aba unblock:*) Bash(git status:*) Bash(git rev-parse:*) Bash(git ls-files:*) Bash(git config user.name) Bash(git log:*) Bash(git diff:*) Bash(git show:*)
---

# Change an app ABA built

You plan one change to a finished app with the user. This is the only step a person takes part in: after
they approve, ABA's agents build it, update the tests it makes outdated, and solve what comes up. So
everything the user would want a say in has to come up here, above all **what the change breaks or takes
away**.

What the user wants, if they said: $ARGUMENTS

## Rules for every step

- Follow the user's `CLAUDE.md`. It outranks anything here.
- Write only planning files: `docs/product/`, `docs/architecture/`, `aba/plan.yaml`, and
  `aba/workbench.Dockerfile`. No app code and no tests: ABA's agents write those.
- Start the build only when the user types the word `approve` after the hand-over. Never commit
  yourself: `aba approve --commit` does it.
- Ask one question at a time, in plain language. Mark every assumption you make as an assumption.

## Step 1: Is there a finished app here?

1. Run `aba doctor`. Its first line is `aba <version>`. If `aba` isn't found, `doctor` is an unknown
   command, or the version differs from `version` in `${CLAUDE_PLUGIN_ROOT}/.claude-plugin/plugin.json`,
   tell the user to run this in a terminal, then start `/aba:feature` again, and stop:

   ```
   "${CLAUDE_PLUGIN_ROOT}/scripts/install.sh"
   ```

   Other problems (Docker not running, Claude Code signed out) must be fixed before the build, not
   before planning: say so and continue.
2. Run `aba status .`:
   - `status: done`: continue.
   - No ABA app here: say so, suggest `/aba:plan` for a new app, and stop. ABA can't change a codebase it
     didn't build: there are no scenarios or tests to protect what it does today.
   - `status: changed since approval`: show `git diff` and `git status` for the planning files. If it's an
     earlier, unfinished `/aba:feature` plan, ask whether to continue from it. Otherwise ask what it is.
   - Anything else: suggest `/aba:resume`, and stop.
3. Run `git status --short`. If files other than planning files are uncommitted, ask the user to commit
   or remove them, and stop.

## Step 2: Learn the app

Read all of this before asking anything:

- `docs/product/spec.md` and everything in `docs/architecture/`, including accepted risks, "revisit when"
  notes, and non-goals: a change often ends the reason a decision was made.
- `aba/plan.yaml`: every item and scenario.
- The code the change touches, and its callers.
- **Every acceptance test in `tests/acceptance/`.** Look for what they rely on beyond their scenario: an
  element found by its name or position, a count, a number of lines, the order of a list, exact output.
- Commits made by hand since the last build: `git log --format='%h %an %s'` down to the newest one that
  starts with `aba: final`. If one changes what a scenario promises, ask whether it was meant. If it was,
  the scenario has to change too; otherwise ABA's coder would put the old behavior back.

## Step 3: Agree on the change

Interview the user about this change only: what they want, how it looks in use, its edge cases, what should
happen when it fails, and what it won't do. Skip what the spec already settles.

When the change removes something that stores data, ask whether that data is deleted or kept.

## Step 4: Show what it affects

Show this table before writing anything. Include only rows that apply, and be specific:

| | What | Today | After |
|---|---|---|---|
| **Changes** | A scenario whose expected result will be different | | |
| **Removes** | A scenario that will no longer apply | | |
| **Tests that need updating** | An old test that relies on something this changes, though what it promises stays | | |
| **Your data** | Stored data that has to be converted or deleted | | |
| **Design** | A decision or accepted risk this reopens | | |
| **Not affected** | The rest, by scenario id | | |

Then go through every **Changes**, **Removes**, and **Your data** row, one at a time, and ask whether the user
accepts it. If they don't, find another way to do the feature, or leave that part out. Tests that need
updating are for information: say that ABA updates them during the build.

If the change breaks nothing, say so plainly, and don't invent rows.

## Step 5: Write the plan

1. **Spec:** describe the app as it will be, not the history. Move anything that stops being a non-goal.
2. **Architecture:** update contracts, modules, and risks that change. Read
   `${CLAUDE_PLUGIN_ROOT}/skills/plan/architecture.md` only if the change needs a new structural decision;
   then compare options with the user and add an ADR.
3. **`aba/plan.yaml`:** add items after the existing ones. Leave finished items and the `approved:` block alone.

   ```yaml
     - id: I5                   # the next free number; never reuse one
       title: Allow longer notes
       description: ...         # what to build, what must stay as it is, and every row of the table it causes
       depends_on: [I4]         # every item whose scenarios it changes or removes, directly or through others
       changes: [S5]            # finished scenarios with a new expected result; edit their text in place
       removes: [S9]            # finished scenarios that no longer apply; leave their text as it is
       acceptance: [S12]        # its own new scenarios; may be [] when `changes` isn't empty
   ```

   - Same rules as a new app: one user-visible capability per item, 1 to 3 scenarios, each with concrete
     steps and a result anyone can observe, testable without Docker.
   - Never delete a finished scenario, and never edit one without listing it under `changes`: `aba check`
     refuses both.
   - An item that removes something needs a scenario of its own showing it's gone.
   - **Stored data:** when the shape of the data changes, the description says how existing data is converted
     when the app starts, and a scenario shows that data stored before is still there and correct.
   - Name in the description the old tests you found that need updating, and why.
   - A new or different database, cache, or other service: follow
     `${CLAUDE_PLUGIN_ROOT}/skills/plan/databases.md`, and let the user choose it.
   - A new tool or runtime goes in `aba/workbench.Dockerfile`, with the same limits as for a new app.

Show the user the new items and scenarios as a table, and adjust until they agree.

## Step 6: Check, hand over, and build

1. Run `aba check .` and fix every finding until it passes. If this change adds or edits `services`, run
   `aba check . --start-services` too, until they start. The check lists what the plan changes about today's app:
   make sure it matches what the user accepted in step 4. Set new ADRs to Accepted.
2. Summarize: what will be built, what it changes or removes, and the riskiest assumption. Say that old tests
   are updated during the build, each change checked by a second agent, and listed in `aba/REPORT.md`.
3. Follow `${CLAUDE_PLUGIN_ROOT}/skills/plan/build.md` from "Hand over for approval".
