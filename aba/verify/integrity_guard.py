"""Holds the last trusted snapshot of the protected paths and checks against it."""

import json
from pathlib import Path

from aba.verify.integrity import GIT_EXECUTION_TARGETS, changed_paths, take_snapshot


class IntegrityViolation(RuntimeError):
    """Raised when protected paths changed without being allowed."""

    def __init__(self, changed: list[str]):
        super().__init__(f"protected paths changed unexpectedly: {', '.join(changed)}")
        self.changed = changed


class IntegrityGuard:
    """Baseline-and-compare over `aba.verify.integrity` targets.

    The orchestrator re-baselines (`accept_current`) only after verifying, and after its own writes.
    With a `trusted_store` (a file outside the repo), the git-execution part of every accepted
    baseline is saved, so a later run can tell whether git's own files changed while ABA wasn't
    watching, instead of trusting whatever is on disk at startup.
    """

    def __init__(self, repo_root: Path, trusted_store: Path | None = None):
        self._repo_root = repo_root.resolve()
        self._trusted_store = trusted_store
        self._baseline = take_snapshot(self._repo_root)

    def changed(self) -> list[str]:
        """Protected paths that differ from the baseline."""
        return changed_paths(self._baseline, take_snapshot(self._repo_root))

    def verify(self, allowed: frozenset[str] = frozenset()) -> None:
        unexpected = [path for path in self.changed() if path not in allowed]
        if unexpected:
            raise IntegrityViolation(unexpected)

    def accept_current(self) -> None:
        self._baseline = take_snapshot(self._repo_root)
        if self._trusted_store is not None:
            trusted = {target: self._baseline[target] for target in GIT_EXECUTION_TARGETS}
            self._trusted_store.parent.mkdir(parents=True, exist_ok=True)
            self._trusted_store.write_text(json.dumps(trusted, indent=2), encoding="utf-8")

    def verify_git_files_against_trusted_store(self) -> bool:
        """Compare git's own files with the last run's trusted record.

        Returns False when there is no record yet (first run). Raises `IntegrityViolation` when
        they differ.
        """
        if self._trusted_store is None or not self._trusted_store.is_file():
            return False
        trusted = json.loads(self._trusted_store.read_text(encoding="utf-8"))
        current = take_snapshot(self._repo_root, targets=GIT_EXECUTION_TARGETS)
        if trusted.keys() != current.keys():
            raise IntegrityViolation(sorted(set(trusted) ^ set(current)))
        differing = changed_paths(trusted, current)
        if differing:
            raise IntegrityViolation(differing)
        return True
