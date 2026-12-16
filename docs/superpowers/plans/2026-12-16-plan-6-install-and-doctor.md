# ABA Plan 6: Install Script and `aba doctor` — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (Native: build inline, then one fresh review on Opus). Steps use checkbox (`- [ ]`) syntax. The user's rules override the skill's defaults: **tests after implementation, never TDD; never commit** (the user commits).

**Goal:** One command sets a Mac up for ABA, and one command says whether it is ready, so a first build doesn't stop on a missing `aba` or a stopped Docker the way the first session-started build did.

**Architecture:** A thin `scripts/install.sh` does the steps only a shell can (find uv, install the `aba` command), then hands over to a new `aba doctor`, which runs the readiness checks in Python by reusing ABA's own code (the Docker client and compose version check in `runtime.py`, a sign-in check next to the `claude -p` adapter in `llm.py`), so what the doctor checks is what a run needs. `/aba:plan` runs `aba doctor` before it starts a build and points at the install script when `aba` is missing.

**Tech Stack:** POSIX `sh` (the script), Python 3.12, uv, pytest; Docker CLI; `claude auth status --json` (local, spends no usage).

**Spec:** `docs/superpowers/HANDOFF.md`: "Install script details", "Decided 2026-12-16" (install bullet, work list item 3); README §1 (setup).

Work list item 3. Out of scope: `/aba:resume` (item 2), security fixes (item 4), release (item 5), Linux.

## Calls made in this plan (check these)

- **Thin script, checks in Python (`aba doctor`).** Bash checks would duplicate what ABA already knows (the compose version rule, how Docker outages are detected) and drift from it. In Python they reuse that code, get unit tests with ABA's fakes, and are callable on their own: by `/aba:plan` before a build, and by you any time.
- **The script installs only ABA, and checks the rest.** It doesn't install uv, Docker Desktop, or Claude Code: Docker Desktop needs its own installer and a license prompt, and quietly running `brew install` on someone's Mac is more than an install script for a tool should do. For each missing piece it prints the exact command or link and stops.
- **Editable when run from a git checkout, otherwise a fixed copy.** `scripts/install.sh` in a clone (a `.git` folder at the repo root) runs `uv tool install --editable`, so your edits take effect, and a re-run never swaps your editable install for a copy. From the plugin cache it runs `uv tool install --reinstall`. It prints which.
- **Pre-building the workbench image is asked, not assumed** (several minutes, about 4 GB): the script asks when it runs in a terminal, and `--build-image` / `--no-build-image` decide without asking. `aba doctor --build-image` does the same later. It builds the base image only; an app's own `workbench.Dockerfile` adds layers on top, and the base layers (the slow part) come from Docker's cache.
- **Sign-in is checked with `claude auth status --json`** (`loggedIn`), which is local and spends no usage. Not with a `claude -p` call.
- **Version check:** `aba --version` is added, and `aba doctor` reports it. `/aba:plan` compares it with the plugin's `version` and, when they differ, says to re-run the install script. A plugin update without a matching `aba` would otherwise fail on whatever the new skill expects.
- **`/aba:plan` runs `aba doctor` twice:** at the start it warns about what's missing without stopping (planning needs no Docker); before step 7's build it requires a clean result, so a stopped Docker is caught before `aba approve` runs, not after.

## Global Constraints

- macOS only; on anything else both the script and `aba doctor` say so plainly and exit 1.
- Compose minimum stays `runtime.MINIMUM_COMPOSE_VERSION` (2.24); never a second copy of it.
- `install.sh` is POSIX `sh`, mode 755, safe to re-run, and makes no changes outside `uv tool` and Docker images.
- Every failure line names the fix as a command or a link; plain language.

## Review Focus

1. **Docker Desktop installed but not running** (the first real run's stop): doctor says "start Docker Desktop", exit 1.
2. **`~/.local/bin` not on PATH** after the install: the script must say so and give `uv tool update-shell`, not report success.
3. **Re-running the script from your clone** must keep the editable install.
4. **Docker CLI present, Compose older than 2.24**: doctor names the version found and the minimum.
5. **Claude Code installed but signed out**: doctor says `claude auth login`.

---

### Task 1: `aba doctor` and `aba --version`

**Files:**
- Modify: `aba/runtime.py` (compose version check as a function; base-image build), `aba/llm.py` (sign-in check), `aba/cli.py` (commands)
- Test: `tests/test_runtime.py`, `tests/test_llm.py`, `tests/test_cli.py`

**Interfaces:**
- Produces: `require_compose_version(docker: DockerClient) -> str` (returns the version; raises `ComposeUnavailable`), used by `ComposeStack.require_compose` too; `build_base_image(docker: DockerClient) -> str` (tag; skips when present; raises `WorkbenchBuildFailed`); `is_claude_signed_in(run=subprocess.run) -> bool` (raises `ClaudeUnavailable` when `claude` isn't installed); `aba doctor [--build-image]`, `aba --version`.

- [ ] **Step 1:** In `runtime.py`, move the body of `ComposeStack.require_compose` into `require_compose_version(docker)`; the method calls it. Add `build_base_image(docker)`: `image_recipe` of an empty temporary folder, `image inspect`, else `build` (same timeout and error as `_ensure_image`). Share the inspect-then-build lines with `_ensure_image` through one private helper.
- [ ] **Step 2:** In `llm.py`, `is_claude_signed_in`: runs `claude auth status --json` (10 s timeout), returns `loggedIn is True`; `FileNotFoundError` → `ClaudeUnavailable("Claude Code isn't installed: https://claude.com/claude-code")`; unreadable output → `False`.
- [ ] **Step 3:** In `cli.py`, `aba doctor`: checks in order, one line each, `ok` or `missing` with the fix, then `ABA <version> is ready.` (exit 0) or `<n> problem(s); fix them and run aba doctor again.` (exit 1):

| Check | Fix shown when it fails |
|---|---|
| macOS | `ABA runs on macOS only for now.` |
| `aba` version | (always ok; prints `aba <version>`) |
| Docker reachable (`docker version`) | CLI missing: `install Docker Desktop: https://www.docker.com/products/docker-desktop/`; unreachable: `start Docker Desktop and wait until it says it's running` |
| Compose ≥ 2.24 | `update Docker Desktop (Compose <found> is older than 2.24)` |
| Claude Code signed in | not installed: the link; signed out: `run: claude auth login` |
| Workbench image (only with `--build-image`) | builds it, printing `building the workbench image (several minutes the first time)...` first |

Docker checks are skipped (and say so) when Docker is unreachable. `--version` comes from `importlib.metadata.version("aba")`.

- [ ] **Step 4: Tests.** `test_runtime.py`: `require_compose_version` (ok, too old, missing) and `build_base_image` (present → no build; absent → one build of the base recipe; failure → `WorkbenchBuildFailed`) with the existing fake Docker client. `test_llm.py`: signed in, signed out, garbage output, `claude` missing. `test_cli.py`: `doctor` all ok → exit 0 and the ready line; Docker unreachable → exit 1 with the start-Docker fix and compose skipped; signed out → `claude auth login`; not macOS → the macOS line; `--version` prints the package version.
- [ ] **Step 5: Run** `uv run pytest -q` — expect green.

---

### Task 2: `scripts/install.sh`

**Files:**
- Create: `scripts/install.sh` (mode 755)
- Test: `tests/test_install.py` (runs the script with stub `uv`, `aba`, `uname` on a temporary `PATH`)

- [ ] **Step 1: Write the script.** `set -eu`. Find the repo root from the script's own location. In order:
  1. Not macOS (`uname -s` ≠ `Darwin`) → say so, exit 1.
  2. No `uv` → `Install uv first: brew install uv (or https://docs.astral.sh/uv/)`, exit 1.
  3. `.git` at the repo root → `uv tool install --editable --reinstall <root>` and print `Installed aba from this checkout (editable: your changes take effect).`; else `uv tool install --reinstall <root>` and `Installed aba (a fixed copy; run this script again after updating the plugin).`
  4. `aba` not on `PATH` → `aba is installed but not on your PATH: run uv tool update-shell, open a new terminal, and run this script again.`, exit 1.
  5. Image: `--build-image` / `--no-build-image`; with neither, ask `Build the workbench image now? It takes several minutes and about 4 GB. [y/N]` when stdin is a terminal, else skip.
  6. `exec aba doctor [--build-image]`: its result is the script's result.
- [ ] **Step 2: Tests** (`tests/test_install.py`, each with stubs that log their arguments): not macOS → exit 1, no `uv` call; no `uv` → the brew line; from a folder with `.git` → `--editable` in the uv call; without `.git` → no `--editable`; `aba` missing after install → the `update-shell` line, exit 1; `--no-build-image` → `aba doctor` without `--build-image`; non-terminal stdin and no flag → no prompt, no `--build-image`; exit code is `aba doctor`'s.
- [ ] **Step 3: Run** `uv run pytest -q tests/test_install.py` — expect pass.

---

### Task 3: `/aba:plan`, README, CLAUDE.md, handoff

**Files:**
- Modify: `skills/plan/SKILL.md`, `README.md`, `CLAUDE.md`, `docs/superpowers/HANDOFF.md`

- [ ] **Step 1: Skill, "Before starting".** Replace the `command -v aba` / `aba check --help` check with: run `aba doctor`. If `aba` isn't found, or its version differs from `version` in `${CLAUDE_PLUGIN_ROOT}/.claude-plugin/plugin.json`, tell the user to run `"${CLAUDE_PLUGIN_ROOT}/scripts/install.sh"` in a terminal and start `/aba:plan` again, and stop. Other problems (Docker stopped, signed out): name them and their fixes, say they're needed before the build, and continue planning.
- [ ] **Step 2: Skill, step 7.** Before `aba approve`, run `aba doctor`; if it fails, show the fixes, and continue when the user says they're done (re-running `aba doctor`). `allowed-tools`: add `Bash(aba doctor:*)`; drop `Bash(command -v aba)` if unused.
- [ ] **Step 3: README §1** becomes: install uv, Docker Desktop, Claude Code; clone; `scripts/install.sh`; add the plugin. Commands list gains `aba doctor [--build-image]` and `aba --version`. **CLAUDE.md** "Getting set up" points at the script and `aba doctor`. **HANDOFF**: item 3 done; the skill's "aba missing" text now names the script.
- [ ] **Step 4: Run** `uv run pytest -q` and `claude plugin validate .` — expect green.

---

## Verification by the user (manual)

1. Quit Docker Desktop, run `aba doctor`: it says to start Docker Desktop, exit 1. Start it, run again: ready.
2. From your clone, run `scripts/install.sh --no-build-image`: it says "editable", and ends with `aba doctor`'s ready line. `uv tool list` still shows your install as editable.
3. Run `scripts/install.sh` with no flag in a terminal and answer `y`: the image builds once; a second run says it's already there.
4. In a fresh folder with Docker stopped, `/aba:plan`: it warns that Docker is needed for the build but plans anyway; at `approve` it stops on the doctor's result until Docker is running.
