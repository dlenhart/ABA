"""The target repo's surroundings: ABA's control directory, the run lock, and hardened git (orchestrator)."""

import fcntl
import hashlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from aba.plan import (
    FINAL_ITEM_ID,
    PLAN_FILE,
    PLAN_PATHS,
    STATE_FILE,
    BuiltWork,
    PlanInvalid,
    compute_plan_hash,
    parse_plan,
)
from aba.policy_gate import Role
from aba.run_state import ItemStatus, RunState
from aba.runtime import PROTECTED_FILES, READ_ONLY_IN_WORKBENCH, repo_identity
from aba.verify import (
    GIT_EXECUTION_TARGETS,
    INTEGRITY_TARGETS,
    IntegrityGuard,
    IntegrityViolation,
    UntrustedRepository,
    find_dangerous_git_settings,
)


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

    @property
    def workbench_image_record_path(self) -> Path:
        """The workbench image tag this repo last used, so the previous one can be removed."""
        return self.root / "workbench-image"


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


def is_run_active(lock_path: Path) -> bool:
    """Whether a run holds the lock right now. Read-only: never creates the lock file."""
    if not lock_path.is_file():
        return False
    with lock_path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False


# --- git repository ---
# The only way the orchestrator runs git: integrity-checked and hardened against repo config.

# Discarding must work when an agent touched e.g. the plan, but never when git's own config or
# hooks changed: those could make the reset itself run code.
_ALLOWED_WHILE_DISCARDING = frozenset(INTEGRITY_TARGETS) - frozenset(GIT_EXECUTION_TARGETS)


# Folders the workbench mounts that hold the app's files; `.git` is git's own to manage.
_MOUNTED_FOLDERS = tuple(path for path in READ_ONLY_IN_WORKBENCH if path != ".git" and path not in PROTECTED_FILES)


class GitCommandFailed(subprocess.CalledProcessError):
    """Raised when git fails on the target repo. The message carries git's own error text."""

    def __str__(self) -> str:
        explanation = (self.stderr or self.output or "").strip() or "git gave no error message"
        return f"git failed (exit {self.returncode}): {explanation}"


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
        # TODO: a `.gitattributes` the coder wrote can hide code from the reviewer as "binary" here.
        # `--text` would fix that but prints real binaries (images) in full.
        pathspecs = [f":(exclude){path}" for path in excluded]
        return self._git("diff", "--no-ext-diff", "--no-textconv", commit, "HEAD", "--", ".", *pathspecs)

    def commits_touching(self, paths: tuple[str, ...], limit: int = 200) -> list[str]:
        """Commits that changed any of `paths`, newest first."""
        output = self._git("log", f"--max-count={limit}", "--format=%H", "--", *paths)
        return output.split()

    def file_bytes_at(self, commit: str, relative_path: str) -> bytes | None:
        self._guard.verify()
        completed = subprocess.run(
            [*self._base_command(), "show", f"{commit}:{relative_path}"], capture_output=True,
        )
        return completed.stdout if completed.returncode == 0 else None

    def files_at(self, commit: str, directory: str) -> list[str]:
        """Repo-relative paths of the files under `directory` in `commit`."""
        return self._git("ls-tree", "-r", "--name-only", "-z", commit, "--", directory).split("\0")[:-1] or []

    def diff_against(self, commit: str, paths: tuple[str, ...]) -> str:
        """The working tree against `commit` for `paths`; untracked files there are shown whole. `--text`,
        because a `.gitattributes` an agent wrote could otherwise hide a change as "binary"."""
        diff = self._git("diff", "--text", "--no-ext-diff", "--no-textconv", commit, "--", *paths)
        untracked = self._git("ls-files", "--others", "--exclude-standard", "-z", "--", *paths).split("\0")
        for relative_path in filter(None, untracked):
            diff += self._git_allowing_exit_one(
                "diff", "--text", "--no-ext-diff", "--no-textconv", "--no-index", "--", "/dev/null", relative_path
            )
        return diff

    def discard_uncommitted_changes(self) -> None:
        """Return the tree to HEAD (ignored files kept).

        Does not re-baseline: the caller decides whether the result is trusted, because an ignored
        file inside a protected path survives a reset and must still be checked.
        """
        self._git("reset", "-q", "--hard", "HEAD", allowed=_ALLOWED_WHILE_DISCARDING)
        # Docker refuses to delete a folder the running workbench has mounted, so git never gets to:
        # the protected folders are emptied first, and the ones left empty are excluded.
        mounted = [directory for directory in _MOUNTED_FOLDERS if self._is_real_directory(directory)]
        for directory in mounted:
            self._remove_untracked_files_in(directory)
        kept = [f"--exclude=/{directory}" for directory in mounted if not any((self._repo_root / directory).iterdir())]
        self._git("clean", "-q", "-f", "-d", *kept, allowed=_ALLOWED_WHILE_DISCARDING)

    def _is_real_directory(self, relative_path: str) -> bool:
        path = self._repo_root / relative_path
        return path.is_dir() and not path.is_symlink()

    def _remove_untracked_files_in(self, directory: str) -> None:
        """Remove a folder's untracked files (ignored ones stay) and the subfolders left empty, but
        not the folder itself."""
        listed = self._git("ls-files", "--others", "--exclude-standard", "-z", "--", directory,
                           allowed=_ALLOWED_WHILE_DISCARDING)
        for relative_path in filter(None, listed.split("\0")):
            path = self._repo_root / relative_path
            if path.is_symlink() or path.is_file():
                path.unlink()
        root = self._repo_root / directory
        for current, _, _ in os.walk(root, topdown=False, followlinks=False):
            if Path(current) != root and not any(Path(current).iterdir()):
                Path(current).rmdir()

    def _base_command(self) -> list[str]:
        return [
            "git", "-C", str(self._repo_root),
            "-c", f"core.hooksPath={self._hooks}",
            "-c", "core.fsmonitor=false",
            "-c", "commit.gpgsign=false",
            "-c", "user.name=ABA",
            "-c", "user.email=aba@localhost",
        ]

    def _git_allowing_exit_one(self, *arguments: str) -> str:
        """For `git diff --no-index`, which exits 1 when the files differ."""
        self._guard.verify()
        completed = subprocess.run([*self._base_command(), *arguments], capture_output=True, text=True)
        if completed.returncode not in (0, 1):
            raise GitCommandFailed(completed.returncode, completed.args, completed.stdout, completed.stderr)
        return completed.stdout

    def _git(self, *arguments: str, allowed: frozenset[str] = frozenset()) -> str:
        self._guard.verify(allowed)
        completed = subprocess.run([*self._base_command(), *arguments], capture_output=True, text=True)
        if completed.returncode != 0:
            raise GitCommandFailed(completed.returncode, completed.args, completed.stdout, completed.stderr)
        return completed.stdout


# --- trusted repository (Facade) ---
# Every ABA command that runs git on the target repo opens it through here first.

@dataclass(frozen=True)
class TrustedRepository:
    guard: IntegrityGuard
    git: HardenedGit


def open_trusted_repository(repo_root: Path, control: ControlDirectory) -> TrustedRepository:
    """Refuse a repo whose git setup could run code before any git command runs.

    Git's own files must match what ABA last trusted, and the config must pass the allowlist audit.
    """
    control.create()
    guard = IntegrityGuard(repo_root, trusted_store=control.trusted_snapshot_path)
    try:
        guard.verify_git_files_against_trusted_store()
    except IntegrityViolation as violation:
        raise UntrustedRepository(
            f"git's own files changed since ABA last ran ({', '.join(violation.changed)}). "
            f"Inspect them; if you made the change, delete {control.trusted_snapshot_path}"
        ) from violation
    findings = find_dangerous_git_settings(repo_root)
    if findings:
        raise UntrustedRepository("refusing to run git in this repo: " + "; ".join(findings))
    return TrustedRepository(guard, HardenedGit(repo_root, control.empty_hooks_directory, guard))


# --- approval history ---
# Finds what the user last approved, so `aba approve` can show what changed since.

class CommitFiles:
    """The plan's files as committed in `commit` (a `PlanFiles` for `compute_plan_hash`)."""

    def __init__(self, git: HardenedGit, commit: str):
        self._git = git
        self._commit = commit

    def read(self, relative_path: str) -> bytes | None:
        return self._git.file_bytes_at(self._commit, relative_path)

    def list_under(self, directory: str) -> list[str]:
        return self._git.files_at(self._commit, directory)


def load_built_work(git: HardenedGit, state: RunState) -> BuiltWork:
    """What the run state says was built. State from before ABA recorded it is filled in from the newest
    plan committed with a run state that still loads."""
    done = [item_id for item_id, item in state.items.items() if item.status is ItemStatus.DONE and item_id != FINAL_ITEM_ID]
    if state.built.items or not done:
        return state.built
    for commit in git.commits_touching((STATE_FILE.as_posix(),)):
        plan_bytes = git.file_bytes_at(commit, PLAN_FILE.as_posix())
        try:
            plan = parse_plan((plan_bytes or b"").decode("utf-8"))
            built = BuiltWork()
            for item_id in done:
                built = built.with_item(plan, item_id)
            return built
        except (PlanInvalid, KeyError):
            continue  # edited badly, or before an item existed; an older commit may do
    return BuiltWork()


def find_last_approved_commit(git: HardenedGit, repo_root: Path, plan_hash: str) -> str | None:
    """The newest commit whose plan files hash to `plan_hash`, or None if history has none."""
    for commit in git.commits_touching(PLAN_PATHS):
        try:
            if compute_plan_hash(repo_root, CommitFiles(git, commit)) == plan_hash:
                return commit
        except ValueError:  # a commit whose plan doesn't parse can't be the approved one
            continue
    return None
