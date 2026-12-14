# Headless Claude Code: verification findings

Date: 2026-12-14. Claude Code 2.1.346, macOS. Experiments ran in a throwaway repo at
`$TMPDIR/aba-verify/App Repo (test)` (spaces and parentheses on purpose), with a sibling
`outside/` directory holding a canary file. Model `haiku` for cost; permission checks are
model-independent. Outcomes were checked on the filesystem, not only from Claude's replies.

Sources: `claude --help` (2.1.346); https://code.claude.com/docs/en/headless;
https://code.claude.com/docs/en/cli-reference; https://code.claude.com/docs/en/errors.

## The invocation these findings settle on

```
claude -p --output-format json \
  --restricted \
  --tools "<role's tools>" \
  --settings <aba-generated settings.json> \
  --permission-mode dontAsk --permission-prompts none \
  --append-system-prompt-file <aba-assembled instructions file> \
  "<role prompt>"   < /dev/null
```

`--restricted` (from `--help`): removes Bash/WebFetch unless `--tools` names them; **ignores user,
project and local settings files** (only managed settings and `--settings` apply); confines the file
tools to the working directory (and `--add-dir`); refuses `bypassPermissions`; and lets only a person
or a permission handler approve writes to settings, git, and tool-configuration files.

## Answers

| # | Question | Answer | Verdict |
|---|---|---|---|
| 1 | Absolute path rule syntax | `Edit(//<absolute path>/**)`; the leading `//` marks an absolute path. A path containing spaces and parentheses works unquoted inside the parentheses (`Edit(//…/App Repo (test)/**)`): write inside allowed, writes elsewhere refused. | Confirmed |
| 2 | Passing settings; deny vs allow | `--settings <file-or-json>`. Under `--restricted` it is the only non-managed settings source. Deny beats allow: `.git/**` and `aba/**` denied despite an allow on the repo root. | Confirmed |
| 3 | Bash prefix rule; compound commands | `Bash(docker exec aba-x-workbench *)` allows `docker exec aba-x-workbench ls`. Refused: `&& touch`, `; touch`, `$(touch …)`, `\| tee outside`, `> outside` redirect, `docker exec aba-x-workbench-evil ls`, `docker run -v $HOME:/host …`, plain `touch`. No canary files were created. | Confirmed |
| 4 | Headless handling of disallowed calls | `--permission-mode dontAsk --permission-prompts none`: refused immediately, reported in `permission_denials`, run continues and exits 0. No hangs (each run took seconds). | Confirmed |
| 5 | Keep plugins/hooks out, keep login | `--restricted` (and `--safe-mode`): OAuth login still works; no plugins, skills, or SessionStart hooks load. **But neither loads any `CLAUDE.md`**, global or project. Without isolation (`--setting-sources user,project`), the superpowers SessionStart hook injects its skill text, which is exactly what we must avoid. `--bare` is out: it disables OAuth. **Resolution:** `--append-system-prompt-file` delivers instructions under `--restricted`; verified the model quotes `~/.claude/CLAUDE.md` rules when it is passed this way. | **Different** (see below) |
| 6 | Read confined to the repo | Yes, by `--restricted` itself: reading the outside canary was refused ("outside the working directory"). No rule needed, and the "repo is under `$HOME`" problem disappears. | Better than assumed |
| 7 | Usage-limit signal | Not reproducible on demand and not specified in the docs read. Ordinary errors: exit code 1, `is_error: true`, `terminal_reason: "api_error"`, `api_error_status` (e.g. 404), `api_error_type` (e.g. `not_found_error`), human-readable `result`. Docs list usage-limit messages as "You've hit your session limit" / "weekly limit" / "Opus limit" / "Sonnet limit", and a 429 maps to `rate_limit`. **Provisional classifier:** `is_error` and (`api_error_status == 429` or `api_error_type` mentions `rate_limit` or `result` matches `hit your .* limit`). | Provisional |

Extra: writing `.claude/settings.json` inside the repo was refused even without a deny rule
(`--restricted` protects it), and a repo-planted `.claude/settings.json` would be ignored anyway.

### Risk found while reading the docs

`CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS` is "the longest time in milliseconds one request
waits for your plan's usage limit … to reset." So Claude Code may **wait silently for the limit to
reset** inside a call instead of failing. ABA should set it low (e.g. `0`) in the child's environment
so the driver gets the failure and controls resume. To confirm when a real limit is hit.

## Consequences for the spec and plans

1. **How CLAUDE.md reaches agents changes (spec §3 "CLAUDE.md in ABA runs").** Isolated runs don't load
   any CLAUDE.md. The driver instead assembles one instructions file per call: the live
   `~/.claude/CLAUDE.md` + the target repo's `CLAUDE.md` (if any) + ABA's block (the three overrides
   and ABA rules), passed with `--append-system-prompt-file`. No ABA-managed block is written into the
   target repo's `CLAUDE.md`. The user's standards still apply, read fresh every call.
2. **`--restricted` is a second boundary**: repo-only reads, protected settings/git files, ignoring repo
   settings. The spec's allow/deny rules stay as the first.
3. **Plan 1 Task 3/4 adjustments:** no Read rules needed; the command builder adds `--restricted`,
   `--tools`, `--permission-mode dontAsk`, `--permission-prompts none`, `--append-system-prompt-file`,
   and the watchdog env var; `defaultMode` isn't set in the settings file (the flag sets it).
4. **Usage-limit classification stays provisional** until a real occurrence is captured;
   `tests/fixtures/claude_output/usage_limit.synthetic.json` is hand-made and labelled as such.
