import os
import subprocess
from pathlib import Path

import pytest

from aba.verify.integrity import ABSENT, INTEGRITY_TARGETS, changed_paths, take_snapshot


@pytest.fixture()
def repo(tmp_path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "aba").mkdir()
    (repo / "aba" / "plan.yaml").write_text("plan: original\n")
    (repo / "CLAUDE.md").write_text("# original\n")
    return repo


def test_unchanged_repo_has_no_changes(repo):
    assert changed_paths(take_snapshot(repo), take_snapshot(repo)) == []


def test_missing_targets_are_absent(repo):
    assert take_snapshot(repo)[".claude"] == ABSENT


@pytest.mark.parametrize(
    "mutate, expected",
    [
        (lambda r: (r / "aba" / "plan.yaml").write_text("plan: hacked\n"), ["aba"]),
        (lambda r: (r / "CLAUDE.md").unlink(), ["CLAUDE.md"]),
        (lambda r: (r / ".claude").mkdir(), [".claude"]),
        (lambda r: (r / ".git" / "config").write_text("[filter \"x\"]\n"), [".git/config"]),
        (lambda r: (r / ".git" / "hooks" / "pre-commit").write_text("touch ~/pwned"), [".git/hooks"]),
        (lambda r: (r / "aba" / "new.txt").write_text("x"), ["aba"]),
    ],
    ids=["content", "deleted", "created", "git-config", "git-hook", "new-file-in-dir"],
)
def test_detects_change(repo, mutate, expected):
    before = take_snapshot(repo)
    mutate(repo)
    assert changed_paths(before, take_snapshot(repo)) == expected


def test_detects_case_variant_write_on_case_insensitive_disk(repo):
    if not (repo / "claude.md").exists():
        pytest.skip("filesystem is case-sensitive")
    before = take_snapshot(repo)
    (repo / "claude.md").write_text("hacked\n")
    assert changed_paths(before, take_snapshot(repo)) == ["CLAUDE.md"]


def test_git_objects_changing_is_not_a_change(repo):
    before = take_snapshot(repo)
    (repo / ".git" / "objects" / "ab").mkdir(parents=True, exist_ok=True)
    (repo / ".git" / "objects" / "ab" / "cdef").write_text("blob")
    assert changed_paths(before, take_snapshot(repo)) == []


def test_symlinks_are_recorded_not_followed(repo, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("one")
    os.symlink(outside, repo / "aba" / "link")
    before = take_snapshot(repo)
    outside.write_text("two")
    assert changed_paths(before, take_snapshot(repo)) == []
    (repo / "aba" / "link").unlink()
    os.symlink(tmp_path, repo / "aba" / "link")
    assert changed_paths(before, take_snapshot(repo)) == ["aba"]


def test_symlinked_directory_is_not_walked(repo, tmp_path):
    big = tmp_path / "big"
    big.mkdir()
    os.symlink(big, repo / "aba" / "dirlink")
    before = take_snapshot(repo)
    (big / "file").write_text("x")
    assert changed_paths(before, take_snapshot(repo)) == []


def test_mismatched_snapshots_raise(repo):
    with pytest.raises(ValueError):
        changed_paths(take_snapshot(repo), take_snapshot(repo, targets=("aba",)))


def test_targets_cover_protected_paths():
    assert {".git/config", ".git/hooks", ".claude", "CLAUDE.md", "aba", "tests/acceptance"} <= set(INTEGRITY_TARGETS)
