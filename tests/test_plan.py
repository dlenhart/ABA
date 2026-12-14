import copy
import pytest
import yaml

from aba.plan import (
    PlanChangedSinceApproval,
    PlanInvalid,
    PlanNotApproved,
    SCHEMA_PATH,
    compute_plan_hash,
    load_plan,
    render_schema,
    require_approved_plan,
)
from tests.helpers import approve_plan, copy_valid_plan_repo, edit_plan


# --- plan model ---

@pytest.fixture()
def repo(tmp_path):
    return copy_valid_plan_repo(tmp_path / "repo", with_git=False)


def test_valid_fixture_loads(repo):
    plan = load_plan(repo)
    assert [item.id for item in plan.items] == ["I1", "I2"]
    assert len(plan.scenarios) == 2
    assert plan.scenarios_for("I2")[0].id == "S2"


def test_rejects_duplicate_yaml_keys(repo):
    path = repo / "aba" / "plan.yaml"
    path.write_text(path.read_text() + "app_kind: cli\n")
    with pytest.raises(PlanInvalid, match="duplicate key 'app_kind'"):
        load_plan(repo)


def _item(document, item_id):
    return next(item for item in document["items"] if item["id"] == item_id)


INVALID_EDITS = {
    "unknown-dependency": lambda d: _item(d, "I1").update(depends_on=["I9"]),
    "cycle": lambda d: _item(d, "I1").update(depends_on=["I2"]),
    "scenario-owned-twice": lambda d: _item(d, "I1").update(acceptance=["S1", "S2"]),
    "scenario-unowned": lambda d: d["scenarios"].append({"id": "S3", "description": "x", "steps": ["x"], "expected": "x"}),
    "item-without-acceptance": lambda d: _item(d, "I1").update(acceptance=[]),
    "dotdot-id": lambda d: _item(d, "I1").update(id="../x"),
    "slash-id": lambda d: _item(d, "I1").update(id="a/b"),
    "reserved-id": lambda d: (_item(d, "I2").update(depends_on=["final"]), _item(d, "I1").update(id="final")),
    "unsupported-service": lambda d: d.update(services=[{"name": "mysql", "version": "8"}]),
    "unknown-key": lambda d: d.update(surprise=True),
    "schema-version-2": lambda d: d.update(schema_version=2),
    "no-items": lambda d: d.update(items=[]),
}


@pytest.mark.parametrize("edit", INVALID_EDITS.values(), ids=INVALID_EDITS.keys())
def test_rejects_invalid_plan(repo, edit):
    edit_plan(repo, edit)
    with pytest.raises(PlanInvalid):
        load_plan(repo)


def test_dependency_order_is_topological_and_stable(repo):
    def reorder(document):
        first, second = document["items"]
        document["items"] = [second, first]
        document["items"].append({"id": "I3", "title": "t", "description": "d", "acceptance": ["S3"]})
        document["scenarios"].append({"id": "S3", "description": "x", "steps": ["x"], "expected": "x"})

    edit_plan(repo, reorder)
    assert [item.id for item in load_plan(repo).items_in_dependency_order()] == ["I1", "I2", "I3"]


def test_schema_file_is_current():
    assert SCHEMA_PATH.read_text() == render_schema()


# --- plan loader ---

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


def test_hash_covers_workbench_dockerfile(repo):
    before = compute_plan_hash(repo)
    (repo / "aba" / "workbench.Dockerfile").write_text("RUN echo hi\n")
    with_dockerfile = compute_plan_hash(repo)
    (repo / "aba" / "workbench.Dockerfile").write_text("RUN echo changed\n")
    assert len({before, with_dockerfile, compute_plan_hash(repo)}) == 3


# --- package (Plan 4) ---


def test_web_plan_requires_package(repo):
    edit_plan(repo, lambda d: d.pop("package"))
    with pytest.raises(PlanInvalid, match="needs `package`"):
        load_plan(repo)


def test_cli_plan_package_optional(repo):
    edit_plan(repo, lambda d: (d.pop("package"), d.update(app_kind="cli")))
    assert load_plan(repo).package is None


@pytest.mark.parametrize("port", [0, 65536])
def test_package_port_out_of_range(repo, port):
    edit_plan(repo, lambda d: d.update(package={"service": "web", "port": port}))
    with pytest.raises(PlanInvalid):
        load_plan(repo)


def test_hash_same_from_working_tree_and_commit(tmp_path):
    from aba.repository import CommitFiles, HardenedGit
    from aba.verify import IntegrityGuard
    from tests.helpers import run_git

    repo = copy_valid_plan_repo(tmp_path / "repo").resolve()
    (repo / "docs" / "product" / "flows").mkdir()
    (repo / "docs" / "product" / "flows" / "a.md").write_text("a")
    (repo / "docs" / "product" / "flows-b.md").write_text("b")  # sorts differently by path vs string
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "plan")
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    git = HardenedGit(repo, hooks, IntegrityGuard(repo))
    assert compute_plan_hash(repo, CommitFiles(git, git.head())) == compute_plan_hash(repo)


# --- stamping approval ---

STAMP_AT = __import__("datetime").datetime(2026, 12, 14, 12, 0, tzinfo=__import__("datetime").timezone.utc)


def test_stamp_approval_replaces_block_and_keeps_comments(repo):
    from aba.plan import stamp_approval

    approve_plan(repo)
    path = repo / "aba" / "plan.yaml"
    text = path.read_text()
    text = "# My plan, keep this comment\n" + text.replace("approved:", "# about approval\napproved:")
    text = text.replace("items:", "# the work\nitems:")
    path.write_text(text)
    edit_before = text
    stamp_approval(repo, "drew", STAMP_AT)
    after = path.read_text()
    assert after.startswith("# My plan, keep this comment\n")
    assert "# about approval\napproved:\n  by: \"drew\"" in after
    assert "# the work\nitems:" in after
    assert after.count("approved:") == 1
    # Everything outside the approval block is byte-for-byte unchanged.
    def without_block(t):
        lines = t.splitlines()
        start = lines.index("approved:")
        end = start + 1
        while end < len(lines) and lines[end].startswith("  "):
            end += 1
        return lines[:start] + lines[end:]
    assert without_block(after) == without_block(edit_before)


def test_stamp_approval_appends_when_missing(repo):
    from aba.plan import stamp_approval

    before = (repo / "aba" / "plan.yaml").read_text()
    approval = stamp_approval(repo, "drew", STAMP_AT)
    after = (repo / "aba" / "plan.yaml").read_text()
    assert after.startswith(before)
    assert approval.plan_hash == compute_plan_hash(repo)


def test_stamped_plan_is_approved(repo):
    from aba.plan import stamp_approval

    stamp_approval(repo, "drew \"quoted\"", STAMP_AT)
    approved = require_approved_plan(repo).approved
    assert approved.by == "drew \"quoted\"" and approved.at == STAMP_AT


def test_stamp_refuses_invalid_plan(repo):
    from aba.plan import stamp_approval

    edit_plan(repo, lambda d: d.update(items=[]))
    with pytest.raises(PlanInvalid):
        stamp_approval(repo, "drew", STAMP_AT)
