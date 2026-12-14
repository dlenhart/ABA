import pytest

from aba.verify.integrity_guard import IntegrityGuard, IntegrityViolation
from tests.git_fixtures import make_committed_repo


@pytest.fixture()
def repo(tmp_path):
    return make_committed_repo(tmp_path / "repo")


def test_verify_passes_when_unchanged(repo):
    IntegrityGuard(repo).verify()


def test_verify_raises_on_git_config_change(repo):
    guard = IntegrityGuard(repo)
    with (repo / ".git" / "config").open("a") as config:
        config.write("[core]\n\tfsmonitor = touch x\n")
    with pytest.raises(IntegrityViolation) as raised:
        guard.verify()
    assert raised.value.changed == [".git/config"]


def test_allowed_change_passes(repo):
    guard = IntegrityGuard(repo)
    (repo / "tests" / "acceptance").mkdir(parents=True)
    guard.verify(allowed=frozenset({"tests/acceptance"}))


def test_accept_current_rebaselines(repo):
    guard = IntegrityGuard(repo)
    (repo / "aba" / "state.json").write_text("{}")
    guard.accept_current()
    guard.verify()
