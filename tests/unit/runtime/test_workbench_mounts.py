import subprocess
from pathlib import Path

import pytest

from aba.policy_gate.policy import InvalidPolicyInput
from aba.runtime.workbench_mounts import (
    READ_ONLY_IN_WORKBENCH,
    prepare_protected_directories,
    workbench_mount_arguments,
)


def make_repo(parent: Path, name: str = "repo") -> Path:
    repo = parent / name
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo.resolve()


def mount_specs(arguments: list[str]) -> list[str]:
    assert arguments[0::2] == ["--mount"] * (len(arguments) // 2)
    return arguments[1::2]


def test_repo_is_mounted_read_write_first(tmp_path):
    repo = make_repo(tmp_path)
    prepare_protected_directories(repo)
    first = mount_specs(workbench_mount_arguments(repo))[0]
    assert first == f"type=bind,src={repo},dst=/workspace"


def test_every_protected_path_is_mounted_read_only(tmp_path):
    repo = make_repo(tmp_path)
    prepare_protected_directories(repo)
    (repo / "CLAUDE.md").write_text("# rules\n")
    specs = mount_specs(workbench_mount_arguments(repo))[1:]
    expected = [
        f"type=bind,src={repo / relative},dst=/workspace/{relative},readonly"
        for relative in READ_ONLY_IN_WORKBENCH
    ]
    assert specs == expected
    assert {".git", ".claude", "aba", "tests/acceptance", "CLAUDE.md"} <= set(READ_ONLY_IN_WORKBENCH)


def test_missing_claude_md_is_skipped_not_created(tmp_path):
    repo = make_repo(tmp_path)
    prepare_protected_directories(repo)
    specs = mount_specs(workbench_mount_arguments(repo))
    assert not any("CLAUDE.md" in spec for spec in specs)
    assert not (repo / "CLAUDE.md").exists()


def test_prepare_creates_missing_protected_directories(tmp_path):
    repo = make_repo(tmp_path)
    prepare_protected_directories(repo)
    for relative in (".claude", "aba", "docs/architecture", "docs/product", "tests/acceptance"):
        assert (repo / relative).is_dir()


def test_unprepared_directory_fails_fast(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(InvalidPolicyInput):
        workbench_mount_arguments(repo)


def test_rejects_repo_without_git(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(InvalidPolicyInput):
        workbench_mount_arguments(plain)


def test_rejects_comma_in_repo_path(tmp_path):
    repo = make_repo(tmp_path, "a,b")
    with pytest.raises(InvalidPolicyInput):
        prepare_protected_directories(repo)


def test_path_with_spaces_and_parentheses(tmp_path):
    repo = make_repo(tmp_path, "App Builder (ABA)")
    prepare_protected_directories(repo)
    assert mount_specs(workbench_mount_arguments(repo))[0].startswith(f"type=bind,src={repo},")
