import pytest
from datetime import datetime, timezone
from pathlib import Path

from aba.llm import parse_claude_output
from aba.observability import (
    BuildStatus, CallLog, CallRecord, describe_build_status, record_from_result, render_report, render_run_summary,
    summarize,
)
from aba.plan import load_plan
from aba.run_state import RunState
from tests.fakes import final_result
from tests.helpers import copy_valid_plan_repo, edit_plan


# --- call log ---

FIXTURES = Path(__file__).parent / "fixtures" / "claude_output"
STARTED = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)


def record(name, exit_code=0, **overrides):
    result = parse_claude_output(exit_code, (FIXTURES / name).read_text())
    values = dict(run_id="r", item_id="I1", round=1, role="coder", started_at=STARTED,
                  duration_seconds=2.5, result=result, status_line="STATUS: READY", outcome="coder_ready")
    values.update(overrides)
    return record_from_result(**values)


def test_record_from_success_fixture():
    entry = record("success.json")
    assert entry.input_tokens == 2 and entry.output_tokens == 264
    assert entry.cost_usd == pytest.approx(0.00083121)
    assert entry.models == ("claude-haiku-5-5",)
    assert entry.turns == 1 and entry.denied_tools == ()


def test_record_from_error_fixture_has_none_for_missing_fields():
    entry = record("error.json", exit_code=1)
    assert entry.is_error and entry.models == ()
    assert entry.cost_usd == 0


def test_append_then_records_round_trip(tmp_path):
    log = CallLog(tmp_path / "run")
    log.append(record("success.json"))
    log.append(record("success.json", role="reviewer"))
    assert [r.role for r in log.records()] == ["coder", "reviewer"]


def test_partial_last_line_is_reported(tmp_path):
    log = CallLog(tmp_path / "run")
    log.append(record("success.json"))
    with (tmp_path / "run" / "calls.jsonl").open("a") as calls:
        calls.write('{"run_id": "r", "item')
    with pytest.raises(ValueError, match="line 2"):
        log.records()


def test_save_prompt_references_instructions_and_numbers_in_order(tmp_path):
    log = CallLog(tmp_path / "run")
    first = log.save_prompt("coder", "the prompt", "sha256:abc, archived at runs/r/instructions-abc.md")
    second = log.save_prompt("qa", "next", "sha256:abc")
    assert (first.name, second.name) == ("0001-coder.md", "0002-qa.md")
    assert "the prompt" in first.read_text() and "Instructions: sha256:abc" in first.read_text()


def test_failed_call_record_has_no_usage(tmp_path):
    from aba.observability import record_for_failed_call

    entry = record_for_failed_call(run_id="r", item_id="I1", round=1, role="coder", started_at=STARTED,
                                   duration_seconds=1800.0, error="timed out", outcome="step_failed")
    log = CallLog(tmp_path / "run")
    log.append(entry)
    assert log.records()[0].exit_code is None and log.records()[0].error == "timed out"


# --- run summary ---

def entry(item, round, role, seconds, cost, outcome, denied=(), usage_limit=False):
    return CallRecord(run_id="r", item_id=item, round=round, role=role,
                      started_at=datetime(2026, 12, 14, tzinfo=timezone.utc), duration_seconds=seconds,
                      exit_code=0, is_error=usage_limit, is_usage_limit=usage_limit, turns=3,
                      input_tokens=1, output_tokens=1, cost_usd=cost, models=("m",), denied_tools=denied,
                      status_line=None, outcome=outcome)


RECORDS = [
    entry("I1", 1, "coder", 10, 0.5, "coder_ready"),
    entry("I1", 1, "reviewer", 5, 0.25, "review_failed", denied=("Bash",)),
    entry("I1", 2, "coder", 10, 0.5, "coder_ready"),
    entry("I2", 1, "coder", 1, None, "step_failed", usage_limit=True),
]


def test_summary_counts_rounds_and_cost_per_role():
    summary = summarize(RECORDS)
    items = {i.item_id: i for i in summary.items}
    assert items["I1"].rounds_used == 2 and items["I1"].calls == 3
    roles = {r.role: r for r in summary.roles}
    assert roles["coder"].calls == 3 and roles["coder"].total_cost_usd == 1.0
    assert summary.total_denials == 1 and summary.usage_limit_stops == 1


def test_render_contains_every_item():
    text = render_run_summary(summarize(RECORDS))
    assert "| I1 | 2 | 3 | coder_ready |" in text and "| I2 |" in text


# --- round records (Plan 4) ---


def test_round_records_parse_driver_findings(tmp_path):
    from aba.observability import read_round_records

    (tmp_path / "1-coder.md").write_text("# I1 round 1: coder -> coder_ready\n\nReason: unit tests: 3 ran\n\n"
                                         "## Agent's final message\n\nSTATUS: READY\nDid it.\n")
    (tmp_path / "1-reviewer.md").write_text("# I1 round 1: reviewer -> review_failed\n\nReason: DO NOT SHIP\n")
    (tmp_path / "2-coder-failed-1.md").write_text("# I1 round 2: coder -> step_failed\n\nReason: timed out\n")
    (tmp_path / "0-final-check.md").write_text("# final round 0: final-check -> final_check_failed\n")
    (tmp_path / "1-diff.patch").write_text("diff")
    (tmp_path / "notes.md").write_text("not a findings file")
    records = read_round_records(tmp_path)
    assert [(r.round, r.step, r.outcome) for r in records] == [
        (0, "final-check", "final_check_failed"), (1, "coder", "coder_ready"),
        (1, "reviewer", "review_failed"), (2, "coder", "step_failed")]
    assert records[1].reason == "unit tests: 3 ran" and records[1].final_message == "STATUS: READY\nDid it."


# --- build status ---


@pytest.fixture()
def approved_repo(tmp_path):
    from tests.helpers import approve_plan, copy_valid_plan_repo

    repo = copy_valid_plan_repo(tmp_path / "repo")
    approve_plan(repo)
    return repo


def _save_state(repo, **statuses):
    from aba.plan import load_plan
    from aba.run_state import ItemState, ItemStatus, new_run_state, save_run_state

    state = new_run_state(load_plan(repo), "run-1")
    items = {item_id: ItemState(status=ItemStatus(status), blocked_reason="round limit" if status == "blocked" else None)
             for item_id, status in statuses.items()}
    state = state.model_copy(update={"items": {**state.items, **items}})
    save_run_state(repo, state)
    return state


def test_status_running_wins(approved_repo):
    assert describe_build_status(approved_repo, is_running=True)[0] is BuildStatus.RUNNING


def test_status_not_approved(tmp_path):
    from tests.helpers import copy_valid_plan_repo

    status, text = describe_build_status(copy_valid_plan_repo(tmp_path / "repo"), is_running=False)
    assert status is BuildStatus.NOT_APPROVED and "aba approve . --commit" in text


def test_status_changed_since_approval(approved_repo):
    (approved_repo / "docs/product/spec.md").write_text("# changed\n")
    status, text = describe_build_status(approved_repo, is_running=False)
    assert status is BuildStatus.CHANGED_SINCE_APPROVAL and "approve it again" in text


def test_status_not_started(approved_repo):
    assert describe_build_status(approved_repo, is_running=False)[0] is BuildStatus.NOT_STARTED


def test_status_blocked_names_the_item_and_reason(approved_repo):
    _save_state(approved_repo, I1="done", I2="blocked")
    status, text = describe_build_status(approved_repo, is_running=False)
    assert status is BuildStatus.BLOCKED
    assert "Blocked on I2" in text and "aba unblock . I2" in text and "I2         blocked: round limit" in text


def test_status_cut_off(approved_repo):
    from aba.policy_gate import Role
    from aba.run_state import StepMarker, save_run_state

    state = _save_state(approved_repo, I1="coding")
    save_run_state(approved_repo, state.model_copy(update={"in_progress": StepMarker(item_id="I1", round=1, role=Role.CODER)}))
    status, text = describe_build_status(approved_repo, is_running=False)
    assert status is BuildStatus.CUT_OFF and "partway through I1 round 1" in text


def test_status_done_and_stopped(approved_repo):
    _save_state(approved_repo, I1="done", I2="done", final="done")
    assert describe_build_status(approved_repo, is_running=False)[0] is BuildStatus.DONE
    _save_state(approved_repo, I1="done", I2="qa")
    status, text = describe_build_status(approved_repo, is_running=False)
    assert status is BuildStatus.STOPPED and "aba run ." in text


def test_status_first_line_names_the_status_and_lists_report_files(approved_repo):
    _save_state(approved_repo, I1="done", I2="done", final="done")
    (approved_repo / "aba/REPORT.md").write_text("# Report\n")
    _, text = describe_build_status(approved_repo, is_running=False, shown_repo="../recipes")
    lines = text.splitlines()
    assert lines[0] == "status: done"
    assert "`aba start ../recipes`" in lines[1]
    assert lines[-1] == "Files: aba/REPORT.md"


def test_status_after_the_plan_gained_an_item_is_not_done(approved_repo):
    from tests.helpers import approve_plan, edit_plan

    _save_state(approved_repo, I1="done", I2="done", final="done")

    def add_item(document):
        document["items"].append({"id": "I9", "title": "More", "description": "More.", "acceptance": ["S9"]})
        document["scenarios"].append({"id": "S9", "description": "More", "steps": ["Do"], "expected": "Done"})
    edit_plan(approved_repo, add_item)
    approve_plan(approved_repo)
    status, text = describe_build_status(approved_repo, is_running=False)
    assert status is BuildStatus.STOPPED
    assert "gained items" in text and "I9         pending (added to the plan)" in text


def test_status_when_the_plan_dropped_an_item(approved_repo):
    from tests.helpers import approve_plan, edit_plan

    _save_state(approved_repo, I1="done", I2="done")

    def drop_item(document):
        document["items"] = [item for item in document["items"] if item["id"] != "I2"]
        document["scenarios"] = [scenario for scenario in document["scenarios"] if scenario["id"] != "S2"]
    edit_plan(approved_repo, drop_item)
    approve_plan(approved_repo)
    status, text = describe_build_status(approved_repo, is_running=False)
    assert status is BuildStatus.PLAN_DROPPED_ITEMS and "no longer has I2" in text


def test_unreadable_state_is_a_plain_refusal(approved_repo):
    from aba.observability import RunStateUnreadable

    (approved_repo / "aba/state.json").write_text("{not json")
    with pytest.raises(RunStateUnreadable, match="aba/state.json can't be read"):
        describe_build_status(approved_repo, is_running=False)


# --- report ---

@pytest.mark.parametrize("app_kind, claim", [
    ("cli", "Every acceptance scenario passes in the workbench, and the packaged app's image builds"),
    ("web", "Every acceptance scenario passes, in the workbench and in the packaged app."),
])
def test_report_claims_only_what_was_tested(tmp_path, app_kind, claim):
    repo = copy_valid_plan_repo(tmp_path / "repo")
    if app_kind == "cli":
        edit_plan(repo, lambda document: (document.pop("package"), document.update(app_kind="cli")))
    report = render_report(load_plan(repo), RunState(run_id="r", items={}), final_result(), "", summarize([]), "app")
    assert claim in report
