import copy

import pytest
import yaml

from aba.orchestrator.plan_loader import load_plan
from aba.orchestrator.plan_model import SCHEMA_PATH, PlanInvalid, render_schema
from tests.plan_fixtures import copy_valid_plan_repo, edit_plan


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
    "unsupported-toolchain": lambda d: d.update(toolchains=["java@21"]),
    "toolchain-without-version": lambda d: d.update(toolchains=["node"]),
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
