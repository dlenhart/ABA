"""The workbench port: how the orchestrator runs commands in the app's container.

The Docker adapter arrives in Plan 3; tests use `tests.fakes.fake_workbench.FakeWorkbench`.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from aba.policy_gate.policy import WORKBENCH_NAME_PATTERN

REPORTS_MOUNT = "/aba-reports"
_SLUG_MAXIMUM_LENGTH = 40


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    output_tail: str
    timed_out: bool


class Workbench(Protocol):
    """A running workbench container for one target repo."""

    name: str

    def execute(self, command: str, environment: dict[str, str], timeout_seconds: int) -> CommandResult:
        """Run a shell command in the repo mount; never raises for a failing command."""

    def read_report(self, report_name: str) -> str | None:
        """Text of `<REPORTS_MOUNT>/<report_name>`, or None if absent."""

    def clear_report(self, report_name: str) -> None:
        """Delete `<REPORTS_MOUNT>/<report_name>` if present."""


def workbench_name_for(repo_root: Path) -> str:
    """`aba-<slug>-workbench`, where the slug comes from the repo folder name."""
    slug = re.sub(r"[^a-z0-9]+", "-", repo_root.resolve().name.lower()).strip("-")[:_SLUG_MAXIMUM_LENGTH].strip("-")
    if not slug:
        raise ValueError(f"can't derive a workbench name from {repo_root.name!r}")
    name = f"aba-{slug}-workbench"
    if not WORKBENCH_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"derived workbench name {name!r} is invalid")
    return name
