"""Stage 1, context builder: the grounded input for each agent call (instructions and prompt)."""

from dataclasses import dataclass
from pathlib import Path
from string import Template

from aba.plan import Item, Plan, Scenario
from aba.policy_gate import ACCEPTANCE_TEST_DIRECTORY, Role
from aba.run_state import MAX_ROUNDS
from aba.verify import describe_compose_rules


# --- aba rules ---
# ABA's own rules, appended last to every agent's instructions so they override the user's
# standing rules where they conflict (stop-and-discuss, never commit, no browser testing).

ABA_RULES = """\
You are one step in ABA, an unattended build pipeline. No human is available during this step.
- Do not stop to ask or discuss. Make reasonable decisions, and list each one under a "## Decisions" heading in your final message (what, why, alternatives).
- Do not run git and do not commit. ABA commits after checking your work.
- Run every build, test, install, and app command through `docker exec <workbench> ...` as given in your task. Nothing runs on the host.
- Browser and visual testing is allowed inside the workbench.
- Never edit aba/, docs/architecture/, docs/product/, CLAUDE.md, .claude/, or .git/. Only QA edits tests/acceptance/.
- Begin your final message with your status line, exactly as your task specifies, on the first line.
"""


# --- instructions ---
# Assembles the instructions file passed with --append-system-prompt-file.
#
# Agents run with `claude --restricted`, which loads no CLAUDE.md, so the user's standing rules and
# the project's rules are delivered here, read fresh on every call, with ABA's rules last.

USER_HEADING = "# The user's standing instructions"
PROJECT_HEADING = "# This project's instructions"
ABA_HEADING = "# ABA rules (these override anything above)"


def build_instructions_file(user_claude_md: Path, repo_root: Path, destination: Path) -> Path:
    resolved_destination = destination.resolve()
    if resolved_destination.is_relative_to(repo_root.resolve()):
        raise ValueError(f"instructions file must be outside the repo: {resolved_destination}")
    sections: list[str] = []
    if user_claude_md.is_file():
        sections.append(f"{USER_HEADING}\n\n{user_claude_md.read_text(encoding='utf-8').strip()}")
    project_claude_md = repo_root / "CLAUDE.md"
    if project_claude_md.is_file():
        sections.append(f"{PROJECT_HEADING}\n\n{project_claude_md.read_text(encoding='utf-8').strip()}")
    sections.append(f"{ABA_HEADING}\n\n{ABA_RULES.strip()}")
    resolved_destination.parent.mkdir(parents=True, exist_ok=True)
    resolved_destination.write_text("\n\n".join(sections) + "\n", encoding="utf-8")
    return resolved_destination


# --- prompts ---
# Fills each role's prompt template (`aba/prompts/<role>.md`) for one step.
#
# Templates use `string.Template`; a literal dollar sign in a template must be written `$$`.

# Inside the package, so a non-editable install (`uv tool install`) carries them.
PROMPTS_DIRECTORY = Path(__file__).parent / "prompts"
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
    is_test_review: bool = False


def build_role_prompt(context: PromptContext, plan: Plan) -> str:
    template_name = "test_reviewer" if context.is_test_review else str(context.role)
    template = Template((PROMPTS_DIRECTORY / f"{template_name}.md").read_text(encoding="utf-8"))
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
        service_connections=_render_service_connections(plan),
        packaging_rules=describe_compose_rules(plan),
        effect_on_finished_app=_render_effect_on_finished_app(context.item, plan),
    )


def _render_effect_on_finished_app(item: Item, plan: Plan) -> str:
    lines = [f"- It changes [{scenario_id}] {plan.scenario(scenario_id).description}. What the list above says is the new "
             f"behavior. Its tests are in `{ACCEPTANCE_TEST_DIRECTORY}/{plan.owner_of(scenario_id)}/`."
             for scenario_id in item.changes]
    lines += [f"- It removes [{scenario_id}] {plan.scenario(scenario_id).description}: the app must no longer do this. "
              f"Its tests are in `{ACCEPTANCE_TEST_DIRECTORY}/{plan.owner_of(scenario_id)}/`."
              for scenario_id in item.removes]
    return "\n".join(lines) or "- The plan names nothing it changes or removes."


def _render_scenarios(scenarios: tuple[Scenario, ...]) -> str:
    blocks = []
    for scenario in scenarios:
        steps = "\n".join(f"  {number}. {step}" for number, step in enumerate(scenario.steps, start=1))
        blocks.append(f"- [{scenario.id}] {scenario.description}\n{steps}\n  Expected: {scenario.expected}")
    return "\n".join(blocks)


def _render_run_commands(plan: Plan) -> str:
    return "\n".join(f"- {name}: {command}" for name, command in plan.run.model_dump().items())


def _render_service_connections(plan: Plan) -> str:
    if not plan.services:
        return "The plan uses no database server or other service, so no connection variables are set."
    variables = ", ".join(f"`${variable}` ({service.name})" for service in plan.services
                          for variable in service.connection_variables)
    return f"These are set inside the workbench, to reach the plan's services: {variables}."
