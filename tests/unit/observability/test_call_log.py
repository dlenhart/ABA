from datetime import datetime, timezone
from pathlib import Path

import pytest

from aba.llm.runner import parse_claude_output
from aba.observability.call_log import CallLog, record_from_result

FIXTURES = Path(__file__).parents[2] / "fixtures" / "claude_output"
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
    from aba.observability.call_log import record_for_failed_call

    entry = record_for_failed_call(run_id="r", item_id="I1", round=1, role="coder", started_at=STARTED,
                                   duration_seconds=1800.0, error="timed out", outcome="step_failed")
    log = CallLog(tmp_path / "run")
    log.append(entry)
    assert log.records()[0].exit_code is None and log.records()[0].error == "timed out"
