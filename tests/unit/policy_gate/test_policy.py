import json
import subprocess
from pathlib import Path

import pytest

from aba.policy_gate.policy import (
    ACCEPTANCE_TEST_DIRECTORY,
    PROTECTED_PATHS,
    InvalidPolicyInput,
    bash_rule_for_workbench,
    build_permission_settings,
    path_rule,
    write_permission_settings,
)
from aba.policy_gate.roles import Role

WORKBENCH = "aba-sample-workbench"


def make_repo(parent: Path, name: str = "repo") -> Path:
    repo = parent / name
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo.resolve()


def permissions(repo: Path, role: Role) -> dict:
    return build_permission_settings(repo, WORKBENCH, role)["permissions"]


def writing_rules(directory: Path) -> set[str]:
    return {path_rule(tool, directory, True) for tool in ("Edit", "Write")}


def test_coder_can_edit_repo_root(tmp_path):
    repo = make_repo(tmp_path)
    assert path_rule("Edit", repo, True) in permissions(repo, Role.CODER)["allow"]
    assert path_rule("Write", repo, True) in permissions(repo, Role.CODER)["allow"]


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize("protected", PROTECTED_PATHS)
def test_every_role_denies_protected_paths(tmp_path, role, protected):
    repo = make_repo(tmp_path)
    deny = permissions(repo, role)["deny"]
    for tool in ("Edit", "Write"):
        assert path_rule(tool, repo / protected, True) in deny
        assert path_rule(tool, repo / protected, False) in deny


def test_coder_denied_acceptance_tests(tmp_path):
    repo = make_repo(tmp_path)
    assert writing_rules(repo / ACCEPTANCE_TEST_DIRECTORY) <= set(permissions(repo, Role.CODER)["deny"])


def test_qa_allowed_only_acceptance_tests(tmp_path):
    repo = make_repo(tmp_path)
    allow = permissions(repo, Role.QA)["allow"]
    file_rules = {rule for rule in allow if rule.startswith(("Edit(", "Write("))}
    assert file_rules == writing_rules(repo / ACCEPTANCE_TEST_DIRECTORY)


def test_reviewer_has_no_edit_write_or_bash_allow(tmp_path):
    repo = make_repo(tmp_path)
    allow = permissions(repo, Role.REVIEWER)["allow"]
    assert not [rule for rule in allow if rule.startswith(("Edit", "Write", "Bash"))]
    assert writing_rules(repo) <= set(permissions(repo, Role.REVIEWER)["deny"])


@pytest.mark.parametrize("role", [Role.CODER, Role.QA])
def test_bash_allow_is_exact_workbench_rule(tmp_path, role):
    repo = make_repo(tmp_path)
    bash_rules = [rule for rule in permissions(repo, role)["allow"] if rule.startswith("Bash")]
    assert bash_rules == [bash_rule_for_workbench(WORKBENCH)]
    assert bash_rules == ["Bash(docker exec aba-sample-workbench *)"]


@pytest.mark.parametrize("role", list(Role))
def test_never_bypass_mode(tmp_path, role):
    repo = make_repo(tmp_path)
    settings = build_permission_settings(repo, WORKBENCH, role)
    assert set(settings) == {"permissions"}
    assert set(settings["permissions"]) == {"allow", "deny"}
    assert "bypassPermissions" not in json.dumps(settings)


def test_repo_path_with_spaces_and_parentheses(tmp_path):
    repo = make_repo(tmp_path, "App Builder (ABA)")
    expected_rule = f"Edit(/{repo.as_posix()}/**)"
    assert expected_rule.endswith("/App Builder (ABA)/**)")
    assert expected_rule in permissions(repo, Role.CODER)["allow"]


def test_absolute_rules_use_double_slash(tmp_path):
    repo = make_repo(tmp_path)
    assert path_rule("Edit", repo, True).startswith("Edit(//")


def test_symlinked_repo_resolves_to_real_path(tmp_path):
    repo = make_repo(tmp_path)
    link = tmp_path / "link-to-repo"
    link.symlink_to(repo)
    assert build_permission_settings(link, WORKBENCH, Role.CODER) == build_permission_settings(
        repo, WORKBENCH, Role.CODER
    )


def test_rejects_missing_repo(tmp_path):
    with pytest.raises(InvalidPolicyInput):
        build_permission_settings(tmp_path / "nope", WORKBENCH, Role.CODER)


def test_rejects_repo_without_git(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(InvalidPolicyInput):
        build_permission_settings(plain, WORKBENCH, Role.CODER)


@pytest.mark.parametrize(
    "bad_name", ["other-container", "aba-x-workbench; rm", "aba-x-workbench *", "ABA-X-workbench", ""]
)
def test_rejects_bad_workbench_name(tmp_path, bad_name):
    repo = make_repo(tmp_path)
    with pytest.raises(InvalidPolicyInput):
        build_permission_settings(repo, bad_name, Role.CODER)


def test_rejects_relative_path_rule():
    with pytest.raises(InvalidPolicyInput):
        path_rule("Edit", Path("relative/dir"), True)


def test_write_permission_settings_round_trips_json(tmp_path):
    repo = make_repo(tmp_path)
    settings = build_permission_settings(repo, WORKBENCH, Role.QA)
    written = write_permission_settings(settings, tmp_path / "out" / "settings.json")
    assert json.loads(written.read_text()) == settings


def test_reviewer_tools_are_read_only():
    from aba.policy_gate.policy import TOOLS_BY_ROLE

    assert set(TOOLS_BY_ROLE[Role.REVIEWER]) == {"Read", "Grep", "Glob", "WebFetch", "WebSearch"}
    assert {"Bash", "Edit", "Write"} <= set(TOOLS_BY_ROLE[Role.CODER])
    assert set(TOOLS_BY_ROLE) == set(Role)
