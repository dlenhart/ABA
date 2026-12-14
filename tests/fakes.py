"""Fakes for the orchestrator's ports: Claude, the workbench, and Docker."""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from aba.llm import AgentInvocation, ClaudeOutputUnreadable, ClaudeResult
from aba.runtime import CommandResult, DockerResult


# --- fake claude runner ---

Script = Callable[[AgentInvocation, Path], ClaudeResult]


@dataclass
class FakeClaudeRunner:
    script: list[Script]
    invocations: list[AgentInvocation] = field(default_factory=list)

    def run(self, invocation: AgentInvocation) -> ClaudeResult:
        if not self.script:
            raise AssertionError("Claude was called more times than scripted")
        self.invocations.append(invocation)
        return self.script.pop(0)(invocation, invocation.working_directory)


def _result(text: str, denied: tuple[str, ...] = (), is_error: bool = False, is_usage_limit: bool = False) -> ClaudeResult:
    raw = {
        "type": "result", "result": text, "is_error": is_error, "num_turns": 2, "total_cost_usd": 0.01,
        "usage": {"input_tokens": 10, "output_tokens": 20}, "modelUsage": {"claude-test": {}},
        "permission_denials": [{"tool_name": tool} for tool in denied],
    }
    return ClaudeResult(exit_code=1 if is_error else 0, final_text=text, is_error=is_error,
                        is_usage_limit=is_usage_limit, raw=raw)


def reply(text: str, edits: dict[str, str] | None = None, denied: tuple[str, ...] = (),
          before: Callable[[Path], None] | None = None) -> Script:
    """An agent that writes `edits` (repo-relative path → content) and answers `text`."""
    def act(invocation: AgentInvocation, repo: Path) -> ClaudeResult:
        if before:
            before(repo)
        for relative_path, content in (edits or {}).items():
            path = repo / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        return _result(text, denied)
    return act


def usage_limit(edits: dict[str, str] | None = None) -> Script:
    def act(invocation: AgentInvocation, repo: Path) -> ClaudeResult:
        for relative_path, content in (edits or {}).items():
            (repo / relative_path).parent.mkdir(parents=True, exist_ok=True)
            (repo / relative_path).write_text(content)
        return _result("You've hit your session limit", is_error=True, is_usage_limit=True)
    return act


def unreadable() -> Script:
    def act(invocation: AgentInvocation, repo: Path) -> ClaudeResult:
        raise ClaudeOutputUnreadable("stdout is not JSON: ''")
    return act


# --- fake workbench ---

@dataclass
class FakeWorkbench:
    """Scripted workbench: each execute pops (result, report text to 'write' to the cleared report)."""

    name: str = "aba-test-workbench"
    scripted: list[tuple[CommandResult, str | None]] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    environments: list[dict[str, str]] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    reports: dict[str, str] = field(default_factory=dict)
    fail_quiesce: str | None = None
    fail_ensure_running: str | None = None
    playwright_installed: str = ""  # what the version probe reports; empty = app doesn't use it
    raise_on_execute: Exception | None = None
    _last_cleared: str | None = None

    def execute(self, command: str, environment: dict[str, str], timeout_seconds: int) -> CommandResult:
        if self.raise_on_execute is not None:
            raise self.raise_on_execute
        from aba.verify import PLAYWRIGHT_VERSION_PROBE
        if command == PLAYWRIGHT_VERSION_PROBE:
            self.events.append("probe")
            return CommandResult(0, self.playwright_installed, False)
        if command == "printenv ABA_PLAYWRIGHT_VERSION":
            return CommandResult(0, "1.66.0\n", False)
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

    def ensure_running(self) -> None:
        self.events.append("ensure_running")
        if self.fail_ensure_running:
            from aba.runtime import WorkbenchUnavailable
            raise WorkbenchUnavailable(self.fail_ensure_running)

    def quiesce(self) -> None:
        self.events.append("quiesce")
        if self.fail_quiesce:
            from aba.runtime import WorkbenchUnavailable
            raise WorkbenchUnavailable(self.fail_quiesce)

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


# --- fake docker ---

OK = DockerResult(0, "", "", False)


@dataclass
class FakeDocker:
    """Records every docker call. A scripted response is chosen by the first argument that matches a
    key in `responses` (checked as a prefix of the joined argv); otherwise the call succeeds."""

    responses: dict[str, list[DockerResult]] = field(default_factory=dict)
    calls: list[list[str]] = field(default_factory=list)
    stdins: list[str | None] = field(default_factory=list)

    def run(self, arguments, timeout_seconds, stdin=None):
        self.calls.append(list(arguments))
        self.stdins.append(stdin)
        joined = " ".join(arguments)
        for prefix in sorted(self.responses, key=len, reverse=True):
            if joined.startswith(prefix) and self.responses[prefix]:
                return self.responses[prefix].pop(0)
        if arguments[-1:] == ["/proc/1/task/1/children"]:
            return DockerResult(0, "7\n", "", False)  # the workbench's main process
        if arguments[:3] == ["inspect", "-f", "{{.State.Running}}"]:
            return DockerResult(0, "true\n", "", False)
        return OK

    def commands(self, prefix: str) -> list[list[str]]:
        return [call for call in self.calls if " ".join(call).startswith(prefix)]


# --- fake final check ---

def final_result(passed: bool = True, failing_section: str = "unit tests", details: str = "failed: unit") -> "FinalCheckResult":
    from aba.verify import FinalCheckResult, GateResult

    names = ("fresh checkout", "unit tests", "acceptance tests", "smoke test", "packaged run", "output scan")
    sections = tuple(
        (name, GateResult(True, f"{name}: passed", "") if passed or name != failing_section
         else GateResult(False, f"{name}: failed", details))
        for name in names
    )
    outcome = "passed" if passed else "failed"
    return FinalCheckResult(passed, sections, {"S1": outcome, "S2": outcome}, {"S1": outcome, "S2": outcome},
                            "http://localhost:8080", ("src/hash.py:2 md5: weak hash",))


@dataclass
class FakeFinalCheck:
    """Scripted final check: each call pops a result, or raises it if it's an exception."""

    results: list = field(default_factory=list)
    calls: int = 0

    def __call__(self, workbench, plan):
        self.calls += 1
        outcome = self.results.pop(0) if self.results else final_result()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
