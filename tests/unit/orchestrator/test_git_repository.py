import os
import stat

import pytest

from aba.orchestrator.git_repository import HardenedGit
from aba.verify.integrity_guard import IntegrityGuard, IntegrityViolation
from tests.git_fixtures import make_committed_repo, plant_filter


@pytest.fixture()
def hooks(tmp_path):
    directory = tmp_path / "empty-hooks"
    directory.mkdir()
    return directory


def hardened(repo, hooks):
    return HardenedGit(repo, hooks, IntegrityGuard(repo))


def test_commit_all_returns_new_head(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "repo")
    git = hardened(repo, hooks)
    before = git.head()
    (repo / "new.txt").write_text("x")
    assert git.commit_all("add new") != before
    assert not git.is_dirty()


def test_is_dirty_sees_untracked(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "repo")
    git = hardened(repo, hooks)
    (repo / "untracked.txt").write_text("x")
    assert git.changed_files() == ["untracked.txt"]


def test_changed_files_reports_both_sides_of_rename(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "repo")
    git = hardened(repo, hooks)
    os.rename(repo / "README.md", repo / "README2.md")
    from tests.git_fixtures import run_git
    run_git(repo, "add", "-A")
    assert set(git.changed_files()) == {"README.md", "README2.md"}


def test_discard_removes_untracked_but_keeps_ignored(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "repo")
    git = hardened(repo, hooks)
    (repo / "README.md").write_text("changed")
    (repo / "junk.txt").write_text("x")
    (repo / "ignored.txt").write_text("keep")
    git.discard_uncommitted_changes()
    assert (repo / "README.md").read_text() == "hello\n"
    assert not (repo / "junk.txt").exists()
    assert (repo / "ignored.txt").exists()


def test_discard_works_after_plan_tamper(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "repo")
    git = hardened(repo, hooks)
    (repo / "aba" / "plan.yaml").write_text("plan: hacked\n")
    git.discard_uncommitted_changes()
    assert (repo / "aba" / "plan.yaml").read_text() == "plan: x\n"
    git.head()  # baseline accepted: further calls work


def test_git_refuses_after_config_tamper(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "repo")
    git = hardened(repo, hooks)
    marker = tmp_path / "filter-ran"
    plant_filter(repo, marker)
    with pytest.raises(IntegrityViolation):
        git.commit_all("would run the filter")
    with pytest.raises(IntegrityViolation):
        git.discard_uncommitted_changes()
    assert not marker.exists()


def test_hooks_do_not_run(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "repo")
    marker = tmp_path / "hook-ran"
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
    git = hardened(repo, hooks)
    (repo / "x.txt").write_text("x")
    git.commit_all("commit with planted hook")
    assert not marker.exists()


def test_hooks_directory_must_be_empty_and_outside(tmp_path):
    repo = make_committed_repo(tmp_path / "repo")
    inside = repo / "hooks"
    inside.mkdir()
    with pytest.raises(ValueError):
        HardenedGit(repo, inside, IntegrityGuard(repo))
    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    (nonempty / "x").write_text("x")
    with pytest.raises(ValueError):
        HardenedGit(repo, nonempty, IntegrityGuard(repo))


def test_repo_path_with_spaces_and_parentheses(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "App Repo (test)")
    git = hardened(repo, hooks)
    (repo / "x.txt").write_text("x")
    git.commit_all("works")
    assert not git.is_dirty()
