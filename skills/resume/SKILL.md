---
name: resume
description: Picks up an ABA build in this repo - says where it stands, reports a finished one, helps with a block, and continues a stopped one in the background. Use when the user types /aba:resume, or asks how an ABA build went or to continue one.
allowed-tools: Bash(aba doctor:*) Bash(aba status:*) Bash(aba run:*) Bash(aba unblock:*) Bash(aba approve:*) Bash(aba check:*) Bash(git log:*) Bash(git config user.name)
---

# Pick up an ABA build

For a build started from a terminal, or from a Claude session that has since closed. Follow the
user's `CLAUDE.md` throughout; it outranks anything here. Plain language; one question at a time.

## 1. Check the tools

Run `aba doctor`. Its first line is `aba <version>`.

- If `aba` isn't found, `doctor` is an unknown command, or the version differs from `version` in
  `${CLAUDE_PLUGIN_ROOT}/.claude-plugin/plugin.json`, tell the user to run this in a terminal, then
  start `/aba:resume` again, and stop:

  ```
  "${CLAUDE_PLUGIN_ROOT}/scripts/install.sh"
  ```

- Other problems (Docker not running, Claude Code signed out) only matter if the build is to
  continue; `${CLAUDE_PLUGIN_ROOT}/skills/plan/build.md` checks again before starting it.

## 2. Find where the build stands

Run `aba status .` (if this folder has no `aba/plan.yaml`, say there's no ABA app here, suggest
`/aba:plan`, and stop). Its first line is `status: <status>`; the rest says what to do next. Then:

| Status | What you do |
|---|---|
| `running` | Say a build is running now, and that `/aba:resume` later will report it. Start nothing |
| `done` | Summarize `aba/REPORT.md`, including the decisions the agents made that the plan didn't, and say how to try the app, as the end of `${CLAUDE_PLUGIN_ROOT}/skills/plan/build.md` describes |
| `blocked` | Summarize `aba/BLOCKED.md`, then do what the exit-2 row of `${CLAUDE_PLUGIN_ROOT}/skills/plan/build.md` step 4 says (changing the plan needs the user's approval again, below) |
| `cut off`, `stopped`, `not started` | Say which, in plain words, and ask whether to continue the build. A plain yes is enough: the plan is already approved |
| `not approved`, `changed since approval` | See "Approving", below |
| `plan dropped items` | Say which items, and that the build can't continue until they're back in the plan (or the user starts the app over in a new repo). Change nothing yourself |

### Approving

Approval needs the user to see what they approve, and to type the word `approve`.

1. Run `aba check .`. If it reports problems, show them; nothing can be approved until they're
   fixed (`/aba:plan` can help).
2. Run `aba approve . --dry-run` and summarize what it shows: what changed since the last approval,
   or the whole plan if it was never approved.
3. Ask the user to type `approve` to approve it and continue. Anything else approves nothing.
4. On `approve`: `git config user.name`, then `aba approve . --yes --commit --by "<name>"`, and
   continue the build.

## 3. Continue the build

Follow `${CLAUDE_PLUGIN_ROOT}/skills/plan/build.md` from step 1 of "Run the build". If the user names a model
(for example "continue with sonnet"), pass it on as that file says.
