import os
import pytest
import stat

from aba.policy_gate import Role
from aba.repository import (
    is_run_active,
    ControlDirectory,
    GitCommandFailed,
    HardenedGit,
    RunAlreadyActive,
    RunLock,
    default_control_root,
    run_lock_path,
)
from aba.verify import IntegrityGuard, IntegrityViolation
from tests.helpers import make_committed_repo, plant_filter, run_git


# --- control directory ---

def test_control_root_inside_repo_raises(tmp_path):
    with pytest.raises(ValueError):
        ControlDirectory(tmp_path / "repo" / ".aba", tmp_path / "repo")


def test_default_root_is_outside_repo_and_stable(tmp_path):
    repo = tmp_path / "App Repo (test)"
    repo.mkdir()
    root = default_control_root(repo)
    assert root == default_control_root(repo)
    assert not root.is_relative_to(repo.resolve())
    assert root.name.startswith("app-repo-test-")


def test_create_makes_empty_hooks_directory(tmp_path):
    control = ControlDirectory(tmp_path / "control", tmp_path / "repo").create()
    assert control.empty_hooks_directory.is_dir()
    assert control.settings_path(Role.QA).name == "settings-qa.json"


def test_second_lock_raises(tmp_path):
    lock = tmp_path / "repo" / ".git" / "aba-run.lock"
    with RunLock(lock):
        with pytest.raises(RunAlreadyActive):
            with RunLock(lock):
                pass


def test_lock_released_after_exit(tmp_path):
    lock = tmp_path / "x.lock"
    with RunLock(lock):
        pass
    with RunLock(lock):
        pass


def test_case_variant_paths_share_lock_and_control_root(tmp_path):
    repo = tmp_path / "MyRepo"
    (repo / ".git").mkdir(parents=True)
    variant = tmp_path / "myrepo"
    if not variant.exists():
        pytest.skip("filesystem is case-sensitive")
    assert default_control_root(repo).name.split("-")[-1] == default_control_root(variant).name.split("-")[-1]
    with RunLock(run_lock_path(repo)):
        with pytest.raises(RunAlreadyActive):
            with RunLock(run_lock_path(variant)):
                pass


def test_archive_instructions_once_per_content(tmp_path):
    control = ControlDirectory(tmp_path / "control", tmp_path / "repo").create()
    first = control.archive_instructions("run1", "# rules")
    again = control.archive_instructions("run1", "# rules")
    changed = control.archive_instructions("run1", "# rules, edited")
    assert first == again != changed
    assert len(list((control.root / "runs" / "run1").iterdir())) == 2
    assert str(tmp_path) not in first


# --- git repository ---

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
    from tests.helpers import run_git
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


def test_discard_keeps_empty_protected_directories(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "repo")
    (repo / ".claude").mkdir()
    git = hardened(repo, hooks)
    (repo / "empty").mkdir()
    git.discard_uncommitted_changes()
    assert (repo / ".claude").is_dir() and not (repo / "empty").exists()


def test_discard_removes_files_planted_in_protected_directories(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "repo")
    git = hardened(repo, hooks)
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.json").write_text("{}")
    (repo / "aba" / "extra.md").write_text("x")
    git.discard_uncommitted_changes()
    assert (repo / ".claude").is_dir() and not any((repo / ".claude").iterdir())
    assert (repo / "aba").is_dir() and not (repo / "aba" / "extra.md").exists()


def test_discard_empties_a_protected_folder_with_nothing_committed(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "repo")
    (repo / "tests" / "acceptance" / "I1" / "deep").mkdir(parents=True)
    git = hardened(repo, hooks)
    (repo / "tests" / "acceptance" / "I1" / "deep" / "test_x.py").write_text("x")
    (repo / "tests" / "acceptance" / "ignored.txt").write_text("keep")
    git.discard_uncommitted_changes()
    assert [path.name for path in (repo / "tests" / "acceptance").rglob("*")] == ["ignored.txt"]


def test_discard_never_follows_a_link_in_a_protected_folder(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "repo")
    git = hardened(repo, hooks)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep me")
    (repo / "tests" / "acceptance").mkdir(parents=True)
    (repo / "tests" / "acceptance" / "link").symlink_to(outside)
    (repo / ".claude").symlink_to(outside)
    git.discard_uncommitted_changes()
    assert (outside / "precious.txt").read_text() == "keep me"
    assert not (repo / ".claude").is_symlink() and not (repo / "tests" / "acceptance" / "link").is_symlink()


def test_discard_leaves_gits_own_folders_alone(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "repo")
    git = hardened(repo, hooks)
    before = sorted(path for path in (repo / ".git").rglob("*") if path.is_dir())
    git.discard_uncommitted_changes()
    assert sorted(path for path in (repo / ".git").rglob("*") if path.is_dir()) == before


def test_stash_saves_everything(tmp_path, hooks):
    repo = make_committed_repo(tmp_path / "repo")
    (repo / ".claude").mkdir()
    git = hardened(repo, hooks)
    (repo / "README.md").write_text("changed")
    (repo / "staged.txt").write_text("x")
    run_git(repo, "add", "staged.txt")
    (repo / "untracked.txt").write_text("x")
    assert git.save_uncommitted_changes("cut off")
    assert not git.is_dirty()
    saved = run_git(repo, "stash", "show", "--include-untracked", "--name-only").split()
    assert set(saved) == {"README.md", "staged.txt", "untracked.txt"}


def test_git_failure_carries_gits_own_message(tmp_path, hooks):
    git = hardened(make_committed_repo(tmp_path / "repo"), hooks)
    with pytest.raises(GitCommandFailed, match="no-such-commit"):
        git.diff_since("no-such-commit")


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


# --- approval history (Plan 4) ---


@pytest.fixture()
def plan_repo(tmp_path, hooks):
    from tests.helpers import approve_plan, copy_valid_plan_repo, run_git

    repo = copy_valid_plan_repo(tmp_path / "plan-repo").resolve()
    approve_plan(repo)
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "approved")
    # Opened after each test's edits, as `aba approve` opens the repo after the user's.
    return repo, lambda: hardened(repo, hooks)


def test_last_approved_commit_found_after_later_edits(plan_repo):
    from aba.plan import load_plan
    from aba.repository import find_last_approved_commit
    from tests.helpers import run_git

    repo, open_git = plan_repo
    approved_commit = open_git().head()
    approved_hash = load_plan(repo).approved.plan_hash
    spec = repo / "docs" / "product" / "spec.md"
    spec.write_text(spec.read_text() + "\nMore.\n")
    run_git(repo, "commit", "-q", "-am", "edit spec")
    (repo / "src").mkdir()
    (repo / "src" / "a.js").write_text("x")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "unrelated")
    assert find_last_approved_commit(open_git(), repo, approved_hash) == approved_commit


def test_no_approved_commit_returns_none(plan_repo):
    from aba.repository import find_last_approved_commit

    repo, open_git = plan_repo
    assert find_last_approved_commit(open_git(), repo, "sha256:" + "0" * 64) is None


def test_diff_shows_untracked_plan_file(plan_repo):
    repo, open_git = plan_repo
    commit = open_git().head()
    (repo / "docs" / "product" / "flows.md").write_text("A new flow\n")
    spec = repo / "docs" / "product" / "spec.md"
    spec.write_text(spec.read_text() + "\nChanged line\n")
    diff = open_git().diff_against(commit, ("aba/plan.yaml", "docs/product"))
    assert "+Changed line" in diff
    assert "+A new flow" in diff and "flows.md" in diff


def test_is_run_active_follows_the_lock(tmp_path):
    lock = tmp_path / "aba-run.lock"
    assert is_run_active(lock) is False and not lock.exists()  # never creates it
    with RunLock(lock):
        assert is_run_active(lock) is True
    assert is_run_active(lock) is False
