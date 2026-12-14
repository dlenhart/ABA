import pytest
from datetime import datetime, timezone
from pathlib import Path

from aba.llm import parse_claude_output
from aba.observability import CallLog, CallRecord, record_from_result, render_run_summary, summarize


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
