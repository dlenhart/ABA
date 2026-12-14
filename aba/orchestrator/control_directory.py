"""Files the orchestrator keeps outside the target repo, where agents can't edit them."""

import fcntl
import hashlib
from pathlib import Path

from aba.policy_gate.roles import Role
from aba.runtime.workbench import workbench_name_for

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


def default_control_root(repo_root: Path) -> Path:
    """Keyed on the repo directory's device and inode, not its path: on a case-insensitive disk
    `~/Desktop/app` and `~/desktop/app` are one repo and must share one control directory."""
    resolved = repo_root.resolve()
    slug = workbench_name_for(resolved).removeprefix("aba-").removesuffix("-workbench")
    status = resolved.stat()
    fingerprint = hashlib.sha256(f"{status.st_dev}:{status.st_ino}".encode()).hexdigest()[:8]
    return CONTROL_HOME / f"{slug}-{fingerprint}"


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
