"""Scripted stand-in for Claude: each call runs the next script entry, which may edit the repo."""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from aba.llm.runner import AgentInvocation, ClaudeOutputUnreadable, ClaudeResult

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
