"""Summarizes a run's call log for REPORT.md and BLOCKED.md."""

from collections import defaultdict
from dataclasses import dataclass

from aba.observability.call_log import CallRecord


@dataclass(frozen=True)
class ItemSummary:
    item_id: str
    rounds_used: int
    calls: int
    last_outcome: str


@dataclass(frozen=True)
class RoleSummary:
    role: str
    calls: int
    total_seconds: float
    total_cost_usd: float


@dataclass(frozen=True)
class RunSummary:
    items: tuple[ItemSummary, ...]
    roles: tuple[RoleSummary, ...]
    total_denials: int
    usage_limit_stops: int


def summarize(records: list[CallRecord]) -> RunSummary:
    by_item: dict[str, list[CallRecord]] = defaultdict(list)
    by_role: dict[str, list[CallRecord]] = defaultdict(list)
    for record in records:
        by_item[record.item_id].append(record)
        by_role[record.role].append(record)
    items = tuple(
        ItemSummary(item_id, max(r.round for r in calls), len(calls), calls[-1].outcome)
        for item_id, calls in by_item.items()
    )
    roles = tuple(
        RoleSummary(
            role,
            len(calls),
            round(sum(r.duration_seconds for r in calls), 1),
            round(sum(r.cost_usd or 0.0 for r in calls), 4),
        )
        for role, calls in by_role.items()
    )
    return RunSummary(
        items=items,
        roles=roles,
        total_denials=sum(len(r.denied_tools) for r in records),
        usage_limit_stops=sum(1 for r in records if r.is_usage_limit),
    )


def render_run_summary(summary: RunSummary) -> str:
    lines = ["## Run summary", "", "| Item | Rounds | Calls | Last outcome |", "|---|---|---|---|"]
    lines += [f"| {i.item_id} | {i.rounds_used} | {i.calls} | {i.last_outcome} |" for i in summary.items]
    lines += ["", "| Role | Calls | Seconds | Cost (USD, estimate) |", "|---|---|---|---|"]
    lines += [f"| {r.role} | {r.calls} | {r.total_seconds} | {r.total_cost_usd} |" for r in summary.roles]
    lines += ["", f"Permission denials: {summary.total_denials}. Usage-limit stops: {summary.usage_limit_stops}."]
    return "\n".join(lines) + "\n"
