# ABA Plan 9: Open-Source Release Prep — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (Native, then one fresh review on Opus). The user's rules: **never commit; never push or publish.** Making the repo public is the user's act.

**Goal:** Leave the repo ready for the user to make public: licensed, honest about what it protects against and what it needs, installable from GitHub, and free of local clutter.

**Spec:** `docs/superpowers/HANDOFF.md` work list item 5 and "Decided 2026-12-16".

## Decisions for the user (asked once, before building)

1. **Copyright and author name** for `LICENSE` (MIT) and the plugin's `author`: your name as you want it public.
2. **Public repo name.** Today: `dlenhart/App-Builder-Automation-ABA-` (the trailing hyphen comes from the parentheses). The install line users type includes it (`/plugin marketplace add <owner>/<repo>`). Rename on GitHub first if you want something like `dlenhart/aba`.
3. **`docs/superpowers/`** (plans, handoff, ledgers are already untracked): keep the plans and handoff as development history, or keep only the design (moved to `docs/design.md`).
4. **CI:** a GitHub Actions workflow running `uv run pytest` on each push (macOS runner; no Docker or Claude suites). Yes or no.
5. **Supply chain:** pin the base image by digest and check the gitleaks download against its published checksum. Costs one workbench rebuild (several minutes, about 4 GB). Yes or no.

## Decided with the user (2026-12-16)

1. Name: **Drew D. Lenhart** (LICENSE, plugin and package author).
2. Repo: the user renames it on GitHub to **`dlenhart/ABA`**; every install line, URL, and badge uses `https://github.com/dlenhart/ABA`. Nothing here renames or pushes.
3. **Keep `docs/superpowers/`** public, so people can see how ABA was built; the README links to it.
4. **CI: yes**, on `macos-latest` (free for public repos), with a status badge at the top of the README.
5. **No supply-chain pinning** (base image digest, gitleaks checksum): left as is.
6. **Subscription only** (after the terms research): ABA keeps using the Claude Code login only, no
   API-key support for now; the README's "Usage and terms" quotes the sources and leaves the call to
   each user.

## Tasks

### Task 1: License and identity
- `LICENSE` (MIT, the name from decision 1, 2026). `plugin.json`: `author`, `homepage`, `repository`; `marketplace.json`: `owner` and a `description` (clears `claude plugin validate`'s warnings). `pyproject.toml`: `license = "MIT"`, `authors`, `urls`.

### Task 2: README for strangers
- Top: what ABA is, who it's for, the status (macOS only; v0.1), and requirements.
- **Install from GitHub:** `/plugin marketplace add <owner>/<repo>`, `/plugin install aba@aba`, then the plugin's install script (`/aba:plan` tells you its path) or a clone's `scripts/install.sh`.
- **Security model:** what ABA guards (agents confined to the app repo by permission rules; every build and test command in the workbench container; protected paths read-only; agents' environment allowlisted; the workbench's reduced capabilities; reports read without following links; the packaged app's compose file allowlisted; scans of the output) and what it doesn't (the workbench has network access; agents run under your Claude login; the app's own dependencies are installed from the internet; Docker Desktop's VM is the boundary to your Mac; a determined prompt injection in something an agent reads can still steer its code within those limits). Each line traced to the design or code, no claims beyond them.
- **Usage and terms:** that ABA runs Claude Code non-interactively (`claude -p`) under the user's own login, many calls per build; what Anthropic's current terms and Claude Code docs say about automated use with a subscription versus an API key, quoted with links, researched at build time (no claims beyond the sources; if unclear, say so and link).
- Development docs move under "Working on ABA" (tests, layout, `CLAUDE.md`).

### Task 3: Clean-up
- Delete the four tracked `.DS_Store` files (already in `.gitignore`).
- Decision 3: move or keep `docs/superpowers/`; update links.
- Grep tracked files for local paths, emails, and tokens (`gitleaks` over the repo, the same scanner ABA uses).
- Decisions 4 and 5 if yes: `.github/workflows/test.yml`; the digest and checksum in `aba/workbench/base.Dockerfile` (with a test that the `FROM` line carries a digest).

### Task 4: Final pass
- `uv run pytest -q`, `claude plugin validate .` (no warnings left but the icon), `uv build` (the wheel carries prompts and workbench), and a fresh-clone check: clone into a temporary folder, run `scripts/install.sh --no-build-image` against it in a scratch `uv tool` folder, `aba doctor`.
- HANDOFF: what's left for the user to do to publish (make the repo public or push to the renamed repo; check the README renders), nothing else.
