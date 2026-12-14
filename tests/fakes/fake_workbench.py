from dataclasses import dataclass, field

from aba.runtime.workbench import CommandResult


@dataclass
class FakeWorkbench:
    """Scripted workbench: each execute pops (result, report text to 'write' to the cleared report)."""

    name: str = "aba-test-workbench"
    scripted: list[tuple[CommandResult, str | None]] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    environments: list[dict[str, str]] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    reports: dict[str, str] = field(default_factory=dict)
    _last_cleared: str | None = None

    def execute(self, command: str, environment: dict[str, str], timeout_seconds: int) -> CommandResult:
        if not self.scripted:
            raise AssertionError(f"unexpected workbench command: {command}")
        self.events.append("execute")
        self.commands.append(command)
        self.environments.append(environment)
        result, report_text = self.scripted.pop(0)
        if report_text is not None and self._last_cleared is not None:
            self.reports[self._last_cleared] = report_text
        return result

    def read_report(self, report_name: str) -> str | None:
        return self.reports.get(report_name)

    def clear_report(self, report_name: str) -> None:
        self.events.append("clear")
        self.reports.pop(report_name, None)
        self._last_cleared = report_name


def passing(report_text: str) -> tuple[CommandResult, str]:
    return CommandResult(0, "ok", False), report_text


def junit(*cases: tuple[str, ...]) -> str:
    """JUnit XML from (name, outcome[, file]) cases; outcome is passed, failed, or skipped.

    A `[S<n>]` tag in the name defaults the file to the fixture plan's owner folder (S1→I1, S2→I2)."""
    body = ""
    for case in cases:
        name, outcome = case[0], case[1]
        default_file = "I2/spec.ts" if "[S2]" in name else "I1/spec.ts"
        test_file = case[2] if len(case) > 2 else default_file
        inner = {"passed": "", "failed": "<failure message='x'/>", "skipped": "<skipped/>"}[outcome]
        body += f'<testcase classname="suite" file="{test_file}" name="{name}">{inner}</testcase>'
    return f'<?xml version="1.0"?><testsuites><testsuite name="s">{body}</testsuite></testsuites>'
