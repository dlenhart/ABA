import pytest

from aba.verify.git_config_audit import find_dangerous_git_settings
from tests.git_fixtures import make_committed_repo, plant_filter, run_git


@pytest.fixture()
def repo(tmp_path):
    return make_committed_repo(tmp_path / "repo")


def test_clean_new_repo_has_no_findings(repo):
    assert find_dangerous_git_settings(repo) == []


@pytest.mark.parametrize("key, value", [
    ("filter.x.clean", "cat"),
    ("core.fsmonitor", "true"),
    ("diff.external", "x"),
    ("merge.x.driver", "x"),
    ("diff.x.textconv", "x"),
    ("include.path", "/tmp/other"),
    ("core.sshCommand", "x"),
    ("core.worktree", "/tmp/elsewhere"),
    ("core.excludesFile", "/tmp/x"),
    ("core.attributesFile", "/tmp/x"),
])
def test_flags_dangerous_setting(repo, key, value):
    run_git(repo, "config", key, value)
    assert f"git config {key.lower()} is not on ABA's allowlist" in find_dangerous_git_settings(repo)


def test_bare_true_is_flagged(repo):
    run_git(repo, "config", "core.bare", "true")
    assert "git config core.bare=true must be false" in find_dangerous_git_settings(repo)


def test_ordinary_settings_are_fine(repo):
    run_git(repo, "config", "user.name", "someone")
    run_git(repo, "remote", "add", "origin", "https://example.com/x.git")
    assert find_dangerous_git_settings(repo) == []


def test_gitdir_file_is_flagged(tmp_path):
    repo = tmp_path / "linked"
    repo.mkdir()
    (repo / ".git").write_text("gitdir: /tmp/elsewhere\n")
    assert find_dangerous_git_settings(repo)[0].startswith(".git is not a plain directory")


def test_flags_non_sample_hook(repo):
    (repo / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\n")
    assert "git hook pre-commit" in find_dangerous_git_settings(repo)


def test_audit_does_not_execute_filters(repo, tmp_path):
    marker = tmp_path / "filter-ran"
    plant_filter(repo, marker)
    assert "git config filter.evil.clean is not on ABA's allowlist" in find_dangerous_git_settings(repo)
    assert not marker.exists()
