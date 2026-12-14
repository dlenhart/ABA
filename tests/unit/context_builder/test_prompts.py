import re
from dataclasses import replace

import pytest

from aba.context_builder import prompts
from aba.context_builder.prompts import PromptContext, build_role_prompt
from aba.orchestrator.plan_loader import load_plan
from aba.policy_gate.roles import Role
from tests.plan_fixtures import copy_valid_plan_repo


@pytest.fixture()
def plan(tmp_path):
    return load_plan(copy_valid_plan_repo(tmp_path / "repo", with_git=False))


def context(plan, role=Role.CODER):
    return PromptContext(
        role=role, item=plan.item("I1"), round=2, scenarios=plan.scenarios_for("I1"),
        workbench_name="aba-recipes-workbench", prior_findings="VERDICT: DO NOT SHIP\nfix x",
        review_diff_path=None, user_guidance=None,
    )


@pytest.mark.parametrize("role", list(Role))
def test_each_role_has_a_template_and_fills_every_placeholder(plan, role):
    text = build_role_prompt(context(plan, role), plan)
    assert not re.search(r"\$[a-z_]+", text)
    assert "aba-recipes-workbench" in text


def test_prompt_lists_item_scenarios_only(plan):
    text = build_role_prompt(context(plan), plan)
    assert "[S1] Adding a recipe" in text
    assert "[S2]" not in text


def test_prompt_includes_prior_findings_and_round(plan):
    text = build_role_prompt(context(plan), plan)
    assert "fix x" in text and "round 2 of 3" in text


def test_first_round_says_no_findings(plan):
    text = build_role_prompt(replace(context(plan), prior_findings=""), plan)
    assert "(none: first round)" in text


def test_missing_placeholder_raises(plan, tmp_path, monkeypatch):
    (tmp_path / "coder.md").write_text("Item $item_id and $unknown_thing")
    monkeypatch.setattr(prompts, "PROMPTS_DIRECTORY", tmp_path)
    with pytest.raises(KeyError):
        build_role_prompt(context(plan), plan)
