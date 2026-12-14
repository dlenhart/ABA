"""The only way the orchestrator runs git: integrity-checked and hardened against repo config."""

import subprocess
from pathlib import Path

from aba.verify.integrity import GIT_EXECUTION_TARGETS, INTEGRITY_TARGETS
from aba.verify.integrity_guard import IntegrityGuard

# Discarding must work when an agent touched e.g. the plan, but never when git's own config or
# hooks changed: those could make the reset itself run code.
_ALLOWED_WHILE_DISCARDING = frozenset(INTEGRITY_TARGETS) - frozenset(GIT_EXECUTION_TARGETS)


class HardenedGit:
    """Git on the target repo. Every call verifies protected paths first, then runs with hooks,
    fsmonitor, and signing disabled, so nothing an agent planted can run on the host."""

    def __init__(self, repo_root: Path, empty_hooks_directory: Path, guard: IntegrityGuard):
        self._repo_root = repo_root.resolve()
        hooks = empty_hooks_directory.resolve()
        if not hooks.is_dir() or any(hooks.iterdir()):
            raise ValueError(f"hooks directory must exist and be empty: {hooks}")
        if hooks.is_relative_to(self._repo_root):
            raise ValueError(f"hooks directory must be outside the repo: {hooks}")
        self._hooks = hooks
        self._guard = guard

    def head(self) -> str:
        return self._git("rev-parse", "HEAD").strip()

    def changed_files(self, allowed: frozenset[str] = frozenset()) -> list[str]:
        """Paths changed in the working tree, including untracked files (both sides of renames).

        `allowed` names protected targets already verified as legitimately changed (e.g. QA's
        acceptance tests), so they can be listed before the baseline is moved."""
        output = self._git("status", "--porcelain=v1", "-z", "--untracked-files=all", allowed=allowed)
        entries = output.split("\0")
        paths: list[str] = []
        index = 0
        while index < len(entries):
            entry = entries[index]
            index += 1
            if not entry:
                continue
            status, path = entry[:2], entry[3:]
            paths.append(path)
            if "R" in status or "C" in status:
                paths.append(entries[index])
                index += 1
        return paths

    def is_dirty(self) -> bool:
        return bool(self.changed_files())

    def commit_all(self, message: str) -> str:
        self._git("add", "-A")
        self._git("commit", "-q", "--allow-empty", "-m", message)
        return self.head()

    def file_at_head(self, relative_path: str) -> str | None:
        """Content of a file as committed at HEAD, or None if HEAD doesn't have it."""
        try:
            return self._git("show", f"HEAD:{relative_path}")
        except subprocess.CalledProcessError:
            return None

    def restore_paths(self, relative_paths: list[str]) -> None:
        """Put the given paths back as they are at HEAD; delete them if HEAD doesn't have them."""
        for relative_path in relative_paths:
            if self.file_at_head(relative_path) is not None:
                self._git("checkout", "-q", "HEAD", "--", relative_path)
                continue
            path = self._repo_root / relative_path
            if path.is_symlink() or path.is_file():
                path.unlink()

    def save_uncommitted_changes(self, message: str) -> bool:
        """Stash every uncommitted change, untracked files included. Returns True if anything was saved."""
        if not self.is_dirty():
            return False
        self._git("stash", "push", "-q", "--include-untracked", "-m", message)
        return True

    def diff_since(self, commit: str, excluded: tuple[str, ...] = ()) -> str:
        """Diff from `commit` to HEAD, leaving out `excluded` paths (e.g. the driver's own aba/)."""
        pathspecs = [f":(exclude){path}" for path in excluded]
        return self._git("diff", "--no-ext-diff", "--no-textconv", commit, "HEAD", "--", ".", *pathspecs)

    def discard_uncommitted_changes(self) -> None:
        """Return the tree to HEAD (ignored files kept).

        Does not re-baseline: the caller decides whether the result is trusted, because an ignored
        file inside a protected path survives a reset and must still be checked.
        """
        self._git("reset", "-q", "--hard", "HEAD", allowed=_ALLOWED_WHILE_DISCARDING)
        self._git("clean", "-q", "-f", "-d", allowed=_ALLOWED_WHILE_DISCARDING)

    def _git(self, *arguments: str, allowed: frozenset[str] = frozenset()) -> str:
        self._guard.verify(allowed)
        completed = subprocess.run(
            [
                "git", "-C", str(self._repo_root),
                "-c", f"core.hooksPath={self._hooks}",
                "-c", "core.fsmonitor=false",
                "-c", "commit.gpgsign=false",
                "-c", "user.name=ABA",
                "-c", "user.email=aba@localhost",
                *arguments,
            ],
            capture_output=True, text=True,
        )
        if completed.returncode != 0:
            raise subprocess.CalledProcessError(
                completed.returncode, completed.args, completed.stdout, completed.stderr
            )
        return completed.stdout
