# Architecture method (step 2 of /aba:plan)

Settles how the app is structured, after the product is understood and before the work is broken
into items. Write no product code, scaffolding, or configuration while following this method.

Adapted from the `plan-architecture` skill for ABA, and maintained here on its own.

Follow the user's CLAUDE.md throughout. It outranks anything here.

## Where this fits

- **The product is settled.** `docs/product/spec.md` holds the requirements from step 1 of
  `/aba:plan`. Read it; don't ask again what it answers.
- **This method owns the structure.** Steps 3 to 8 are the comparison of approaches and the design
  document. Produce no second set, even when another planning skill is installed.
- **Hand back after step 9.** Return to `/aba:plan` step 3 (items and scenarios). Don't plan or
  begin implementation: ABA's agents implement the approved plan.

## Choose the size

Propose one, say why, and let the user override it.

| Size | Fits | Output |
|---|---|---|
| **Compact** | One deployable, few modules, little that is hard to undo | One-page overview; ADRs only for commitments others depend on, such as stored data formats, public interfaces, or the platform |
| **Full** | Several modules or deployables, shared data, or a long expected life | Overview plus an ADR for every hard-to-reverse decision |

Every step applies to both sizes. A compact plan answers each in a few lines. Move up a size if the
work turns out larger than it looked. Default to **Compact** for a first version of an app; say why
when proposing Full.

## 1. Frame the problem

ABA builds new apps only, so there is no existing code to read. Start from the product spec.

Establish the purpose, the users, the fixed constraints (platform, language, team, deadline,
existing systems), and the non-goals.

Then rank the three to five qualities that matter most here. Give each a scenario that a design can
pass or fail. These quality scenarios are separate from the acceptance scenarios `/aba:plan` writes
later for each work item:

- Weak: "It should be extensible."
- Useful: "Adding an export format changes one module and no existing tests."

Mark every assumption as an assumption. Ask the user about the ones that would change the design.

## 2. Find change and permanence

List two things:

- **Likely changes:** what will probably vary, and what makes that likely. Boundaries belong here.
- **Costly commitments:** what is expensive to undo, such as stored data formats, public
  interfaces, platform choices, and where data is owned.

Spend design effort on the costly commitments. Keep everything else easy to replace.

## 3. Compare architectures, then stop

Present two or three real candidates. One must be the simplest structure that could work. Leave out
any the constraints rule out, and say so in a line.

For each candidate give a short sketch, how it fares on every scenario from step 1, what it makes
harder, and what it costs to leave later. Compare them in a table.

Recommend one. Label what is fact and what is opinion.

**Stop here. Continue only after the user chooses.**

## 4. Design the chosen architecture

Cover:

- **Modules:** one sentence of responsibility each. Needing "and" suggests two modules.
- **Dependency direction:** which modules may know about which. Core logic must not depend on
  delivery, storage, or vendor details. State any exception and its reason. No cycles.
- **Data ownership:** exactly one module writes each piece of data. Name it.
- **Contracts:** what crosses each boundary, which side defines it, what it validates, and which
  exceptions it raises.
- **Interaction style:** direct call by default. Justify anything asynchronous by naming what it
  buys and how ordering, duplicates, and partial failure are handled.

Draw the modules and their dependencies as a Mermaid diagram whose arrows mean "depends on".

When the software is deployed or operated by someone, also cover deployment, rollback, and how a
failure is noticed.

The stack must build and run in ABA's workbench: its base image and what an app may add are listed
under "The workbench" in `/aba:plan`. The database is the one the user chose:
follow [databases.md](databases.md). The app ships
as a `Dockerfile` and a `docker-compose.yml`.

## 5. Keep a pattern ledger

Name every GoF and architectural pattern in the design, so the vocabulary is shared:

| Pattern | Where | Force that requires it | What it costs | Simpler option it beat |
|---|---|---|---|---|

The force must be a scenario from step 1, a likely change from step 2, a testing need, or a standing
rule of the user's. If the row cannot be completed, remove the pattern.

A pattern the user prefers by rule still gets a row. If its cost looks out of proportion, raise that
once, then defer.

## 6. Stress the design

Trace each of these through the modules on paper:

1. Every scenario from step 1
2. Every likely change from step 2, listing the modules it touches
3. For each module and external dependency: it is slow, unavailable, or returns bad data
4. Edge cases: empty, duplicate, concurrent, interrupted partway, unauthorized, and far larger than
   expected

For every failure, state where it surfaces and what the user sees. A silently absorbed failure is a
defect in the design.

Return to step 4 if a scenario fails, a change spreads further than its size warrants, or a cycle
appears. If the chosen architecture itself cannot pass, stop and discuss it before switching.

## 7. Mark the testing seams

Plan where each part is verified, for the overview:

| Part | Verified by | Seam that makes it possible |
|---|---|---|

Core logic should be unit testable with no network, database, or interface running. Use
integration tests where behavior lives in the interaction. Acceptance tests are QA's: written per
scenario under `tests/acceptance/` during the build. Nobody verifies anything by hand while ABA
builds (its agents run unattended), so list what the user checks by hand after `aba run` finishes,
with the steps. Core logic with no seam is a reason to return to step 4.

## 8. Record the decisions

Write to `docs/architecture/` in the app's repo (ABA's approval covers this folder):

- `overview.md`: framing, scenarios, modules, diagram, data ownership, contracts, pattern ledger,
  stress results, testing seams, open questions
- `decisions/NNNN-short-title.md`: one per decision the chosen size calls for, using the
  [ADR template](templates/adr-template.md), with status Proposed

Never rewrite an accepted ADR to change its decision; add a new one that supersedes it.

Leave committing to the user.

## 9. Stop for the user's read

Give the user the file paths, the decisions that most deserve scrutiny, the assumptions still
unverified, and the strongest argument against this design.

**Continue only when the user is satisfied with the architecture.** Then return to `/aba:plan`
step 3. The ADRs stay Proposed until `/aba:plan` finishes.
