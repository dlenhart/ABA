# Run and watch a build

Read by `/aba:plan` (after the user approves) and `/aba:resume` (to continue a build). The plan is
already approved when you get here; ABA refuses to run one that isn't, or that changed since.

1. Run `aba doctor`. If it reports a problem, show the fixes it gives and wait; when the user says
   they're done, run it again. Start nothing until it passes.
2. Run `aba status .`. If its first line is `status: running`, a build is running now: say so and
   stop. Never start a second one.
3. Start `aba run .` (`ANTHROPIC_MODEL=<model> aba run .` if the user named a model) as a background
   command (the Bash tool's `run_in_background`), so the session stays free and you are told when
   it ends. Tell the user the build has started, that it runs unattended, and that `git log
   --oneline` shows each step. Don't poll it; if the user asks how it is going, run `aba status .`
   and `git log --oneline -10`. If this session closes, the build stops, and nothing is lost:
   `/aba:resume` (or `aba run .` in a terminal) continues it.
4. When it ends, read its exit code and the last lines of its output, then:

   | Exit | Meaning | What you do |
   |---|---|---|
   | 0 | Every scenario passes | Summarize `aba/REPORT.md`, including the decisions the agents made that the plan didn't, and say how to try the app (below) |
   | 2 | An item is blocked | Summarize `aba/BLOCKED.md` and help the user decide: fix code, change the plan (then `aba check .`, and the user approves again by typing `approve`: `aba approve . --yes --commit`), or write guidance under "Your guidance" in `BLOCKED.md`. Then `aba unblock . <item>`, and go back to step 3 |
   | 3 | Claude usage limit | Say so; when the user says to continue, go back to step 3 |
   | 4 | Docker unreachable | Ask the user to start Docker Desktop, then go back to step 1 |
   | 1 | A refusal | Show its one-line message and do what it says, with the user |

## Say how to try the app

The app keeps running in the terminal it was started from, so never give the command alone. Say it
goes in another terminal, and include the folder. For a web app or API:

> In another terminal, try it by running:
>
> ```
> cd "<full path to this repo>"
> aba start .
> ```
>
> Then open <the URL in `aba/REPORT.md`>. Press Ctrl+C in that terminal to stop it.

For a command-line app, give the `docker compose run --rm` command from `aba/REPORT.md` instead, with
real arguments from one of the scenarios: `aba start .` would run it with none.
