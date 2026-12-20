# Manual test plan for Plans 6 to 9

Written 2026-12-16, after Plans 6 to 9 were built and reviewed. The automated suites already pass:
555 unit tests, and all 14 real-Docker tests (`ABA_RUN_DOCKER_TESTS=1`). These are the checks only a
person can do. Tests 1 to 7 spend no Claude usage beyond a short planning chat; test 8 runs a
real build.

Paths below assume the ABA clone at `~/Desktop/current_programs/App Builder Automation (ABA)` and
the test app from the first session-started build at `~/Desktop/current_programs/aba_test`.

## Before you start

- Docker Desktop running, unless a step says to quit it.
- For the Claude steps, start Claude with the plugin loaded from your clone:
  `claude --plugin-dir "<ABA clone>"`. If it's already open, run `/reload-plugins`.

## 1. `aba doctor` when Docker is down

1. Quit Docker Desktop.
2. Run `aba doctor`.
   - **Expect:** `Docker: start Docker Desktop and wait until it says it's running`,
     `Docker Compose: not checked`, a count of problems, exit 1 (`echo $?`).
   - This also settles which message Docker Desktop gives when it's quit. ABA recognizes both
     known forms. If the doctor instead shows `docker version failed: …`, note the text: ABA
     doesn't recognize that message yet.
3. Start Docker Desktop, wait for it, run `aba doctor` again.
   - **Expect:** every line `ok`, then `ABA 0.1.0 is ready.`, exit 0.

## 2. Install script from your clone

1. From the clone: `scripts/install.sh --no-build-image`
   - **Expect:** `Installed aba from this checkout (editable: your changes take effect).`, then the
     doctor's ready line.
2. `uv tool list`
   - **Expect:** `aba` still listed (the install stays editable).

## 3. Install script building the image

1. From the clone: `scripts/install.sh` with no options; answer `y` to the image question.
   - **Expect:** `building the workbench image (several minutes the first time)...`, then a
     `Workbench image: aba-workbench:<tag>` line and the ready line. Several minutes, about 4 GB.
2. Run `scripts/install.sh --build-image` again.
   - **Expect:** quick: the image is already there.

## 4. `aba status` on a finished build

1. `cd ~/Desktop/current_programs/aba_test && aba status .`
   - **Expect:** first line `status: done`, then `Done: every scenario passes…`, the items `I1`,
     `I2`, `I3`, `final` all `done`, `Files: aba/REPORT.md`, exit 0.

## 5. `/aba:resume` on a finished build

1. In Claude (plugin loaded) in `aba_test`: `/aba:resume`
   - **Expect:** it runs `aba doctor` and `aba status .`, then summarizes `aba/REPORT.md`,
     including the decisions the agents made, and gives `aba start .`. It starts nothing.

## 6. `/aba:resume` after the plan changed

1. In `aba_test`, add a line to `docs/product/spec.md` (any text).
2. `/aba:resume`
   - **Expect:** it reports the plan changed since approval, runs `aba check .` and
     `aba approve . --dry-run`, summarizes what changed, and asks you to type `approve`.
3. Reply anything except `approve` (for example "no").
   - **Expect:** nothing is approved (`git log -1` unchanged; `aba status .` still says changed).
4. Undo the edit: `git checkout docs/product/spec.md`.

## 7. `/aba:plan` with Docker stopped

1. Quit Docker Desktop. Make a fresh folder: `mkdir ~/Desktop/current_programs/aba_test2 && cd it && git init`.
2. In Claude (plugin loaded) there: `/aba:plan` with any small idea.
   - **Expect:** at the start, a warning that Docker isn't running and is needed for the build,
     and planning continues anyway.
3. Plan it through to the hand-over and type `approve`.
   - **Expect:** it runs `aba doctor`, shows the Docker fix, and approves nothing until you start
     Docker and say so. Then it approves, commits (`Approve plan (by …)`), and starts the build in
     the background. Stop here if you don't want to spend usage: say "stop the build" or close
     Claude; `aba status .` will say `stopped`, and `/aba:resume` can continue it later.

## 8. One end-to-end web build (spends Claude usage)

The first real run of three things together: the Playwright runner template, the workbench's
reduced privileges with a real browser, and the Postgres `app` role. Expect roughly a dollar or
two on Sonnet.

1. A fresh folder with `git init`, then `/aba:plan` for a tiny web app that stores data in
   Postgres (for example: a page to add notes and list them; notes survive a restart).
2. Check, when it writes `tests/acceptance/playwright.config.ts`, that every `{{…}}` is filled.
3. Type `approve sonnet`.
   - **Expect:** the build runs in the background and the session reports when it ends.
4. When it's done:
   - `aba status .` says `status: done`.
   - `aba/REPORT.md` shows every scenario passing in the workbench and in the packaged app.
   - `aba start .` runs the app; open it in a browser and add a note.
5. If it blocks or fails, note what `aba/BLOCKED.md` (or the session) says. These are the
   likeliest places, all new in Plans 5 to 8:
   - **The browser fails to start** under the reduced capabilities: a capability may need adding
     back in `WORKBENCH_CAPABILITIES` (`aba/runtime.py`), with a reason.
   - **Postgres permission errors:** the `app` role.
   - **The Playwright config** itself.

## 9. `/aba:feature` (added 2026-12-20 with Plan 11; spends Claude usage)

In `aba_test3`, with the plugin loaded:

1. `/aba:feature let notes be up to 500 characters`
   - **Expect:** before you're asked to approve, a table showing that S5 changes from 280 to 500, and a
     question about accepting it. Tests that need updating are listed for information only.
2. `approve sonnet`
   - **Expect:** the build needs nothing from you. `git log --oneline` shows `aba: baseline check -> passed`,
     only the new item being built, and a `test-review` step.
   - `aba/REPORT.md` starts with "Added in this build" and links the diff of the old test. Read that diff:
     the test should check 500 and 501 as strictly as it did 280 and 281.
3. Then `/aba:feature pin a note to the top` (stored data and S2's order change; your notes must survive),
   and one that removes something.

## After testing

- Delete the throwaway folders (`aba_test2`, the web app) when done. To remove an app's Docker
  leftovers, see "What ABA creates in Docker" in `docs/reference.md`.
- Anything that failed: note the step and the output, and bring it to the next session.
