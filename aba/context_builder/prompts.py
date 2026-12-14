"""Fills each role's prompt template (`prompts/<role>.md`) for one step.

Templates use `string.Template`; a literal dollar sign in a template must be written `$$`.
"""

from dataclasses import dataclass
from pathlib import Path
from string import Template

from aba.orchestrator.plan_model import Item, Plan, Scenario
from aba.orchestrator.transitions import MAX_ROUNDS
from aba.policy_gate.policy import ACCEPTANCE_TEST_DIRECTORY
from aba.policy_gate.roles import Role

PROMPTS_DIRECTORY = Path(__file__).parents[2] / "prompts"
NONE_TEXT = "(none)"


@dataclass(frozen=True)
class PromptContext:
    role: Role
    item: Item
    round: int
    scenarios: tuple[Scenario, ...]
    workbench_name: str
    prior_findings: str
    review_diff_path: str | None
    user_guidance: str | None


def build_role_prompt(context: PromptContext, plan: Plan) -> str:
    template = Template((PROMPTS_DIRECTORY / f"{context.role}.md").read_text(encoding="utf-8"))
    return template.substitute(
        item_id=context.item.id,
        item_title=context.item.title,
        item_description=context.item.description,
        round=context.round,
        max_rounds=MAX_ROUNDS,
        scenarios=_render_scenarios(context.scenarios),
        workbench_name=context.workbench_name,
        acceptance_directory=f"{ACCEPTANCE_TEST_DIRECTORY}/{context.item.id}",
        prior_findings=context.prior_findings.strip() or "(none: first round)",
        review_diff_path=context.review_diff_path or NONE_TEXT,
        user_guidance=(context.user_guidance or "").strip() or NONE_TEXT,
        run_commands=_render_run_commands(plan),
    )


def _render_scenarios(scenarios: tuple[Scenario, ...]) -> str:
    blocks = []
    for scenario in scenarios:
        steps = "\n".join(f"  {number}. {step}" for number, step in enumerate(scenario.steps, start=1))
        blocks.append(f"- [{scenario.id}] {scenario.description}\n{steps}\n  Expected: {scenario.expected}")
    return "\n".join(blocks)


def _render_run_commands(plan: Plan) -> str:
    return "\n".join(f"- {name}: {command}" for name, command in plan.run.model_dump().items())
