import pytest

from aba.orchestrator.plan_loader import (
    PlanChangedSinceApproval,
    PlanNotApproved,
    compute_plan_hash,
    require_approved_plan,
)
from tests.plan_fixtures import approve_plan, copy_valid_plan_repo, edit_plan


@pytest.fixture()
def repo(tmp_path):
    return copy_valid_plan_repo(tmp_path / "repo", with_git=False)


def test_hash_has_prefix(repo):
    assert compute_plan_hash(repo).startswith("sha256:")


def test_hash_ignores_approved_block(repo):
    before = compute_plan_hash(repo)
    approve_plan(repo)
    assert compute_plan_hash(repo) == before


def test_hash_changes_when_plan_changes(repo):
    before = compute_plan_hash(repo)
    edit_plan(repo, lambda d: d.update(app_kind="api"))
    assert compute_plan_hash(repo) != before


def test_hash_changes_when_spec_doc_changes(repo):
    before = compute_plan_hash(repo)
    (repo / "docs" / "product" / "spec.md").write_text("# changed\n")
    assert compute_plan_hash(repo) != before


def test_hash_changes_when_doc_added(repo):
    before = compute_plan_hash(repo)
    (repo / "docs" / "architecture" / "decisions").mkdir()
    (repo / "docs" / "architecture" / "decisions" / "0001.md").write_text("adr\n")
    assert compute_plan_hash(repo) != before


def test_require_approved_rejects_missing_approval(repo):
    with pytest.raises(PlanNotApproved):
        require_approved_plan(repo)


def test_require_approved_rejects_changed_plan(repo):
    approve_plan(repo)
    (repo / "docs" / "product" / "spec.md").write_text("# changed after approval\n")
    with pytest.raises(PlanChangedSinceApproval):
        require_approved_plan(repo)


def test_require_approved_accepts_matching_hash(repo):
    approve_plan(repo)
    assert require_approved_plan(repo).approved.by == "tester"
