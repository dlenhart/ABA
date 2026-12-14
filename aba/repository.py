"""The target repo's surroundings: ABA's control directory, the run lock, and hardened git (orchestrator)."""

import fcntl
import hashlib
import subprocess
from pathlib import Path

from aba.policy_gate import Role
from aba.runtime import repo_identity
from aba.verify import GIT_EXECUTION_TARGETS, INTEGRITY_TARGETS, IntegrityGuard


# --- control directory ---
# Files the orchestrator keeps outside the target repo, where agents can't edit them.

CONTROL_HOME = Path.home() / ".aba" / "control"


class RunAlreadyActive(RuntimeError):
    """Raised when another `aba run` holds this repo's lock."""


class ControlDirectory:
    """Settings, instructions, the empty git hooks directory, and the run lock for one repo."""

    def __init__(self, root: Path, repo_root: Path):
        self.root = root.resolve()
        self.repo_root = repo_root.resolve()
        if self.root.is_relative_to(self.repo_root):
            raise ValueError(f"control directory must be outside the repo: {self.root}")

    def create(self) -> "ControlDirectory":
        self.root.mkdir(parents=True, exist_ok=True)
        self.empty_hooks_directory.mkdir(exist_ok=True)
        return self

    def settings_path(self, role: Role) -> Path:
        return self.root / f"settings-{role}.json"

    @property
    def instructions_path(self) -> Path:
        return self.root / "instructions.md"

    @property
    def empty_hooks_directory(self) -> Path:
        return self.root / "empty-git-hooks"

    def archive_instructions(self, run_id: str, instructions: str) -> str:
        """Keep one copy of each distinct instructions file per run, outside the repo.

        Returns a reference for the committed prompt files: the content hash and the archive path
        relative to the control directory (no home path, so nothing personal lands in the repo)."""
        digest = hashlib.sha256(instructions.encode()).hexdigest()
        relative = Path("runs") / run_id / f"instructions-{digest[:12]}.md"
        archive = self.root / relative
        if not archive.exists():
            archive.parent.mkdir(parents=True, exist_ok=True)
            archive.write_text(instructions, encoding="utf-8")
        return f"sha256:{digest}, archived in ABA's control directory at {relative.as_posix()}"

    @property
    def trusted_snapshot_path(self) -> Path:
        return self.root / "trusted-git-files.json"

    @property
    def reports_directory(self) -> Path:
        """Mounted into the workbench at /aba-reports; test runs write JUnit reports here."""
        return self.root / "reports"

    @property
    def services_env_path(self) -> Path:
        """Generated service credentials (mode 600). Never inside the repo."""
        return self.root / "services.env"


def default_control_root(repo_root: Path) -> Path:
    """One control directory per repo identity (folder name plus device and inode), so case variants
    of a path share it and same-named repos don't."""
    return CONTROL_HOME / repo_identity(repo_root)


def run_lock_path(repo_root: Path) -> Path:
    """The lock lives in the repo's own .git directory, so every spelling of the path shares it.
    Agents can't write .git, and it isn't an integrity target."""
    return repo_root / ".git" / "aba-run.lock"


class RunLock:
    """Exclusive, non-blocking lock so two runs can't drive one repo at once."""

    def __init__(self, lock_path: Path):
        self._path = lock_path
        self._handle = None

    def __enter__(self) -> "RunLock":
        self._path.parent.mkdir(parents=True, exist_ok=True)
        handle = self._path.open("w")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            handle.close()
            raise RunAlreadyActive(f"another ABA run holds {self._path}") from error
        self._handle = handle
        return self

    def __exit__(self, *exception) -> None:
        fcntl.flock(self._handle, fcntl.LOCK_UN)
        self._handle.close()
        self._handle = None


# --- git repository ---
# The only way the orchestrator runs git: integrity-checked and hardened against repo config.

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
