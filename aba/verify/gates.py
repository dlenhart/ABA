"""Verification gates: the orchestrator checks results itself instead of trusting agents' reports."""

from dataclasses import dataclass

from aba.orchestrator.plan_model import Plan
from aba.policy_gate.policy import ACCEPTANCE_TEST_DIRECTORY
from aba.runtime.workbench import REPORTS_MOUNT, Workbench
from aba.verify.junit_reports import ReportUnreadable, TestCase, TestReport, parse_junit

UNIT_REPORT = "unit.xml"
ACCEPTANCE_REPORT = "acceptance.xml"
GATE_TIMEOUT_SECONDS = 900
DENIAL_THRESHOLD = 3


@dataclass(frozen=True)
class GateResult:
    """A gate's verdict: `summary` is one line, `details` lists what failed."""

    passed: bool
    summary: str
    details: str


def run_unit_test_gate(workbench: Workbench, plan: Plan) -> GateResult:
    """Run the plan's unit tests; pass only if they exit 0, at least one ran, and none failed."""
    report, failure = _run_tests(workbench, plan.run.unit_tests, UNIT_REPORT, "unit tests")
    if failure:
        return failure
    return _judge(report, "unit tests", missing_scenarios=[], skipped_scenarios=[])


def run_acceptance_gate(workbench: Workbench, plan: Plan, scenario_ids: tuple[str, ...]) -> GateResult:
    """Run the acceptance suite; every scenario needs a passing test tagged `[<id>]` that lives in
    its owning item's `tests/acceptance/<item>/` folder (tests elsewhere are the coder's, not QA's)."""
    report, failure = _run_tests(workbench, plan.run.acceptance_tests, ACCEPTANCE_REPORT, "acceptance tests")
    if failure:
        return failure
    owners = {scenario_id: item.id for item in plan.items for scenario_id in item.acceptance}
    missing, skipped = [], []
    for scenario_id in scenario_ids:
        tag = f"[{scenario_id}]"
        tagged = [
            case for case in report.cases
            if tag in case.name and _is_in_item_folder(case, owners[scenario_id])
        ]
        if not tagged:
            missing.append(scenario_id)
        elif any(case.outcome == "skipped" for case in tagged):
            skipped.append(scenario_id)
    return _judge(report, "acceptance tests", missing, skipped)


def _is_in_item_folder(case: TestCase, item_id: str) -> bool:
    location = case.location.replace("\\", "/").removeprefix("./").removeprefix(f"{ACCEPTANCE_TEST_DIRECTORY}/")
    return location.startswith(f"{item_id}/")


def check_denials(denied_tools: list[str]) -> GateResult:
    """Fail once a step reaches `DENIAL_THRESHOLD` permission denials."""
    count = len(denied_tools)
    summary = f"permission denials: {count} (limit {DENIAL_THRESHOLD})"
    if count >= DENIAL_THRESHOLD:
        return GateResult(False, summary, "denied tools: " + ", ".join(denied_tools))
    return GateResult(True, summary, "")


def _run_tests(workbench: Workbench, command: str, report_name: str, label: str) -> tuple[TestReport | None, GateResult | None]:
    workbench.clear_report(report_name)
    result = workbench.execute(
        command, {"ABA_REPORT_PATH": f"{REPORTS_MOUNT}/{report_name}"}, GATE_TIMEOUT_SECONDS
    )
    if result.timed_out:
        return None, GateResult(False, f"{label}: timed out after {GATE_TIMEOUT_SECONDS}s", result.output_tail)
    if result.exit_code != 0:
        return None, GateResult(False, f"{label}: command exited {result.exit_code}", result.output_tail)
    report_text = workbench.read_report(report_name)
    if report_text is None:
        return None, GateResult(False, f"{label}: no report written to $ABA_REPORT_PATH", result.output_tail)
    try:
        return parse_junit(report_text), None
    except ReportUnreadable as error:
        return None, GateResult(False, f"{label}: report unreadable ({error})", result.output_tail)


def _judge(report: TestReport, label: str, missing_scenarios: list[str], skipped_scenarios: list[str]) -> GateResult:
    summary = f"{label}: {report.ran} ran, {report.failed} failed"
    problems: list[str] = []
    if report.ran == 0:
        problems.append("no tests ran (all skipped)")
    problems += [f"failed: {case.name}" for case in report.cases if case.outcome == "failed"]
    problems += [f"no test for scenario {scenario_id}" for scenario_id in missing_scenarios]
    problems += [f"skipped test for scenario {scenario_id}" for scenario_id in skipped_scenarios]
    return GateResult(not problems, summary, "\n".join(problems))
