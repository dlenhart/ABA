"""Checks a repo's git setup before the driver's first git command, when there's no trusted baseline.

An allowlist, not a denylist: git keeps adding keys that run code or move the work tree
(`core.worktree` sends `reset --hard` and `clean` to another directory), so only keys a fresh
repository uses are accepted.
"""

import re
import subprocess
from pathlib import Path

ALLOWED_GIT_CONFIG_KEYS: tuple[str, ...] = (
    r"core\.repositoryformatversion",
    r"core\.filemode",
    r"core\.logallrefupdates",
    r"core\.ignorecase",
    r"core\.precomposeunicode",
    r"core\.symlinks",
    r"core\.autocrlf",
    r"core\.bare",
    r"init\.defaultbranch",
    r"user\.name",
    r"user\.email",
    r"remote\.[^.]+\.url",
    r"remote\.[^.]+\.pushurl",
    r"remote\.[^.]+\.fetch",
    r"branch\.[^.]+\.remote",
    r"branch\.[^.]+\.merge",
    r"pull\.rebase",
    r"extensions\.objectformat",
)
_ALLOWED = re.compile("|".join(f"(?:{key})" for key in ALLOWED_GIT_CONFIG_KEYS))
_REQUIRED_VALUES = {"core.bare": "false"}


class UntrustedRepository(RuntimeError):
    """Raised when the repo's git setup could run code or redirect the driver's git commands."""


def find_dangerous_git_settings(repo_root: Path) -> list[str]:
    """Return every finding: a `.git` that isn't a plain directory, config keys outside the
    allowlist, required values that differ, and non-sample hooks. Reading never runs code."""
    git_directory = repo_root / ".git"
    if git_directory.is_symlink() or not git_directory.is_dir():
        return [".git is not a plain directory (a gitdir file or link can point anywhere)"]
    findings: list[str] = []
    config_path = git_directory / "config"
    if config_path.is_file():
        listing = subprocess.run(
            ["git", "config", "--file", str(config_path), "--list", "--null"],
            capture_output=True, check=True,
        ).stdout.decode()
        for entry in filter(None, listing.split("\0")):
            key, _, value = entry.partition("\n")
            key = key.lower()
            if not _ALLOWED.fullmatch(key):
                findings.append(f"git config {key} is not on ABA's allowlist")
            elif key in _REQUIRED_VALUES and value.lower() != _REQUIRED_VALUES[key]:
                findings.append(f"git config {key}={value} must be {_REQUIRED_VALUES[key]}")
    hooks = git_directory / "hooks"
    if hooks.is_dir():
        findings += [f"git hook {hook.name}" for hook in sorted(hooks.iterdir()) if not hook.name.endswith(".sample")]
    return findings
