from datetime import datetime, timezone

from aba.observability.call_log import CallRecord
from aba.observability.run_summary import render_run_summary, summarize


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
