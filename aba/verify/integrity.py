"""Fingerprints of the paths agents must not change, so the driver can detect what prevention missed.

The driver takes a snapshot before each agent step and compares after it, and must compare again
before running any git command on the host: a changed `.git/config` can make git execute code.
"""

import hashlib
import os
from pathlib import Path

ABSENT = "absent"

# Only the parts of `.git` that can make git run code or change what it does; objects and refs
# change with every legitimate commit.
GIT_EXECUTION_TARGETS: tuple[str, ...] = (".git/config", ".git/hooks", ".git/info")
INTEGRITY_TARGETS: tuple[str, ...] = (
    *GIT_EXECUTION_TARGETS,
    ".claude",
    "CLAUDE.md",
    "aba",
    "docs/architecture",
    "docs/product",
    "tests/acceptance",
)


def take_snapshot(repo_root: Path, targets: tuple[str, ...] = INTEGRITY_TARGETS) -> dict[str, str]:
    """Return a digest for each target path, or `ABSENT` if it doesn't exist."""
    resolved_repo_root = repo_root.resolve()
    return {target: _digest_path(resolved_repo_root / target) for target in targets}


def changed_paths(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Return the targets whose digest differs between two snapshots."""
    if before.keys() != after.keys():
        raise ValueError("snapshots cover different targets")
    return sorted(target for target in before if before[target] != after[target])


def _digest_path(path: Path) -> str:
    if not path.exists() and not path.is_symlink():
        return ABSENT
    digest = hashlib.sha256()
    if path.is_symlink() or path.is_file():
        _add_entry(digest, Path("."), path)
        return digest.hexdigest()
    for entry in _walk_without_following_symlinks(path):
        _add_entry(digest, entry.relative_to(path), entry)
    return digest.hexdigest()


def _walk_without_following_symlinks(directory: Path) -> list[Path]:
    entries: list[Path] = []
    for current, directory_names, file_names in os.walk(directory, followlinks=False):
        current_path = Path(current)
        entries += [current_path / name for name in directory_names + file_names]
    return sorted(entries)


def _add_entry(digest: "hashlib._Hash", relative_name: Path, entry: Path) -> None:
    # Symlinks are recorded by target, never followed: following one could read outside the repo
    # or hang on a device file.
    digest.update(relative_name.as_posix().encode())
    if entry.is_symlink():
        digest.update(b"\0symlink\0" + str(entry.readlink()).encode())
    elif entry.is_file():
        digest.update(b"\0file\0" + entry.read_bytes())
    else:
        digest.update(b"\0directory\0")
