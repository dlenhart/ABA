"""One JSON line per agent call, plus the exact prompt and instructions each call was given."""

from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from aba.llm.runner import ClaudeResult

CALLS_FILE = "calls.jsonl"
PROMPTS_DIRECTORY = "prompts"


class CallRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    item_id: str
    round: int
    role: str
    started_at: datetime
    duration_seconds: float
    exit_code: int | None
    is_error: bool
    is_usage_limit: bool
    turns: int | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None
    models: tuple[str, ...]
    denied_tools: tuple[str, ...]
    status_line: str | None
    outcome: str
    error: str | None = None


def record_for_failed_call(
    *, run_id: str, item_id: str, round: int, role: str, started_at: datetime,
    duration_seconds: float, error: str, outcome: str,
) -> CallRecord:
    """A record for a call that produced no result (timeout, unreadable output)."""
    return CallRecord(
        run_id=run_id, item_id=item_id, round=round, role=role, started_at=started_at,
        duration_seconds=duration_seconds, exit_code=None, is_error=True, is_usage_limit=False,
        turns=None, input_tokens=None, output_tokens=None, cost_usd=None, models=(), denied_tools=(),
        status_line=None, outcome=outcome, error=error[:1000],
    )


def record_from_result(
    *,
    run_id: str,
    item_id: str,
    round: int,
    role: str,
    started_at: datetime,
    duration_seconds: float,
    result: ClaudeResult,
    status_line: str | None,
    outcome: str,
) -> CallRecord:
    """Build a record from what `claude -p --output-format json` returned. Missing fields stay None."""
    raw = result.raw
    usage = raw.get("usage") or {}
    return CallRecord(
        run_id=run_id,
        item_id=item_id,
        round=round,
        role=role,
        started_at=started_at,
        duration_seconds=duration_seconds,
        exit_code=result.exit_code,
        is_error=result.is_error,
        is_usage_limit=result.is_usage_limit,
        turns=raw.get("num_turns"),
        input_tokens=usage.get("input_tokens"),
        output_tokens=usage.get("output_tokens"),
        cost_usd=raw.get("total_cost_usd"),
        models=tuple((raw.get("modelUsage") or {}).keys()),
        denied_tools=tuple(denial.get("tool_name", "?") for denial in raw.get("permission_denials") or []),
        status_line=status_line,
        outcome=outcome,
    )


class CallLog:
    """Append-only log of a run's agent calls, with the prompt each call was sent."""

    def __init__(self, run_directory: Path):
        self._directory = run_directory
        self._calls = run_directory / CALLS_FILE

    @property
    def directory(self) -> Path:
        return self._directory

    def append(self, record: CallRecord) -> None:
        self._directory.mkdir(parents=True, exist_ok=True)
        with self._calls.open("a", encoding="utf-8") as calls:
            calls.write(record.model_dump_json() + "\n")
            calls.flush()

    def save_prompt(self, role: str, prompt: str, instructions_reference: str) -> Path:
        """Save the next call's prompt; numbered by the prompts already saved, so a call that left
        no record never has its prompt overwritten.

        The instructions file isn't copied here: it contains the user's private CLAUDE.md, and this
        directory is committed to the app's repo. `instructions_reference` says where it's archived."""
        directory = self._directory / PROMPTS_DIRECTORY
        directory.mkdir(parents=True, exist_ok=True)
        index = len(list(directory.glob("*.md"))) + 1
        path = directory / f"{index:04d}-{role}.md"
        path.write_text(f"{prompt}\n\n---\nInstructions: {instructions_reference}\n", encoding="utf-8")
        return path

    def records(self) -> list[CallRecord]:
        if not self._calls.exists():
            return []
        lines = self._calls.read_text(encoding="utf-8").splitlines()
        records = []
        for number, line in enumerate(lines, start=1):
            try:
                records.append(CallRecord.model_validate_json(line))
            except ValueError as error:
                raise ValueError(f"{self._calls} line {number} is not a call record: {error}") from error
        return records
