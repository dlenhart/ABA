import aba.context_builder as prompts
import pytest
import re
from dataclasses import replace

from aba.context_builder import (
    ABA_HEADING,
    ABA_RULES,
    PROJECT_HEADING,
    PromptContext,
    USER_HEADING,
    build_instructions_file,
    build_role_prompt,
)
from aba.plan import load_plan
from aba.policy_gate import Role
from tests.helpers import copy_valid_plan_repo


# --- instructions ---

@pytest.fixture()
def paths(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    user = tmp_path / "home" / "CLAUDE.md"
    user.parent.mkdir()
    return repo, user, tmp_path / "control" / "instructions.md"


def test_instructions_order_and_headings(paths):
    repo, user, destination = paths
    user.write_text("# Global\nEarly returns.")
    (repo / "CLAUDE.md").write_text("# Project\nUse SQLite.")
    text = build_instructions_file(user, repo, destination).read_text()
    assert text.index(USER_HEADING) < text.index("Early returns.") < text.index(PROJECT_HEADING)
    assert text.index("Use SQLite.") < text.index(ABA_HEADING)


def test_aba_rules_come_last(paths):
    repo, user, destination = paths
    user.write_text("rules")
    text = build_instructions_file(user, repo, destination).read_text()
    assert text.rstrip().endswith(ABA_RULES.strip().splitlines()[-1])


def test_missing_claude_md_files_are_skipped(paths):
    repo, user, destination = paths
    text = build_instructions_file(user, repo, destination).read_text()
    assert USER_HEADING not in text and PROJECT_HEADING not in text
    assert ABA_HEADING in text


def test_destination_inside_repo_raises(paths):
    repo, user, _ = paths
    with pytest.raises(ValueError):
        build_instructions_file(user, repo, repo / "instructions.md")


# --- prompts ---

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
    if role is not Role.REVIEWER:  # the reviewer runs no commands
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


# --- prompt content ---

COMMON = ["item_id", "item_title", "item_description", "round", "max_rounds", "scenarios",
          "prior_findings", "user_guidance", "acceptance_directory", "run_commands"]
REQUIRED_PLACEHOLDERS = {
    Role.CODER: COMMON + ["workbench_name", "packaging_rules"],
    Role.REVIEWER: COMMON + ["review_diff_path", "packaging_rules"],
    Role.QA: COMMON + ["workbench_name", "review_diff_path"],
}


@pytest.mark.parametrize("role", list(Role))
def test_every_prompt_uses_its_placeholders(role):
    template = (prompts.PROMPTS_DIRECTORY / f"{role}.md").read_text()
    for placeholder in REQUIRED_PLACEHOLDERS[role]:
        assert f"${placeholder}" in template, f"{role}.md lacks ${placeholder}"


@pytest.mark.parametrize("role, lines", [
    (Role.CODER, ["STATUS: READY", "STATUS: NEEDS_HUMAN <reason>"]),
    (Role.REVIEWER, ["VERDICT: DO NOT SHIP", "VERDICT: SHIP WITH FIXES", "VERDICT: SHIP"]),
    (Role.QA, ["QA: PASS", "QA: FAIL"]),
])
def test_status_line_grammar_present(plan, role, lines):
    text = build_role_prompt(context(plan, role), plan)
    for line in lines:
        assert line in text


def test_reviewer_has_tiers_and_mechanical_verdict(plan):
    text = build_role_prompt(context(plan, Role.REVIEWER), plan)
    for tier in ("WILL BREAK", "WILL COST", "WILL ROT", "NIT"):
        assert tier in text
    assert "disprove" in text and "follows mechanically" in text


def test_qa_mentions_scenario_tags_folder_and_report_path(plan):
    text = build_role_prompt(context(plan, Role.QA), plan)
    assert "tests/acceptance/I1" in text and "[S1]" in text
    assert "$ABA_REPORT_PATH" in text and "$ABA_PLAYWRIGHT_VERSION" in text


def test_literal_dollar_signs_escaped(plan):
    text = build_role_prompt(context(plan, Role.CODER), plan)
    assert "$ABA_REPORT_PATH" in text and "$$" not in text


@pytest.mark.parametrize("role", [Role.CODER, Role.QA])
def test_prompt_says_how_to_write_files_and_run_commands(plan, role):
    text = build_role_prompt(context(plan, role), plan)
    assert "Write and Edit tools" in text and "no `-i`" in text


def test_packaging_rules_in_coder_and_reviewer_prompts(plan):
    for role in (Role.CODER, Role.REVIEWER):
        prompt = build_role_prompt(context(plan, role), plan)
        assert "docker-compose.yml" in prompt and "non-root `USER`" in prompt


@pytest.mark.parametrize("role", [Role.CODER, Role.QA])
def test_prompt_names_the_variables_of_the_plans_services(plan, role):
    from aba.plan import DescribedService, Service

    mongodb = DescribedService(name="mongodb", image="mongo:8.0", port=27017, connection={"MONGODB_URL": "mongodb://{host}"})
    with_services = plan.model_copy(update={"services": (Service(name="redis", version="7"), mongodb)})
    text = build_role_prompt(context(plan, role), with_services)
    assert "`$REDIS_URL` (redis), `$MONGODB_URL` (mongodb)" in text and "DATABASE_URL" not in text
    without = build_role_prompt(context(plan, role), plan.model_copy(update={"services": ()}))
    assert "no database server" in without
