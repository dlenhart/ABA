import pytest

from aba.orchestrator.control_directory import (
    ControlDirectory,
    RunAlreadyActive,
    RunLock,
    default_control_root,
    run_lock_path,
)
from aba.policy_gate.roles import Role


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
