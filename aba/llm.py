"""Adapter over the `claude` CLI, so the driver can be tested with a fake runner.

Flags and output shape were verified in docs/verification/2026-12-claude-headless-findings.md."""

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


# Without this, Claude Code may wait silently inside a call for the usage limit to reset. ABA wants
# the failure back immediately so the driver can save state and resume on its own terms.
USAGE_LIMIT_WAIT_ENVIRONMENT = {"CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS": "0"}

# Provisional: no real usage-limit output has been captured yet (findings, question 7).
_USAGE_LIMIT_MESSAGE = re.compile(r"hit your .*limit", re.IGNORECASE)
_RATE_LIMIT_STATUS = 429

# The only variables passed through to agents. Anything else in the user's shell (tokens, askpass
# helpers, agent sockets) stays out: an allowed `docker exec wb sh -c "...$TOKEN..."` would expand
# it on the host and hand it to a container with open network. Login needs only these (verified).
PASSED_THROUGH_VARIABLES: tuple[str, ...] = ("HOME", "USER", "LOGNAME", "PATH", "LANG", "TMPDIR", "ANTHROPIC_MODEL")


def child_environment(parent_environment: dict[str, str]) -> dict[str, str]:
    """Return the environment for an agent call: the allowlisted variables plus ABA's own."""
    passed_through = {
        name: parent_environment[name] for name in PASSED_THROUGH_VARIABLES if name in parent_environment
    }
    return {**passed_through, **USAGE_LIMIT_WAIT_ENVIRONMENT}


class ClaudeUnavailable(RuntimeError):
    """Raised when the `claude` command isn't installed."""


CLAUDE_INSTALL_URL = "https://claude.com/claude-code"


def is_claude_signed_in(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> bool:
    """Whether Claude Code has a login the agents can use. Reads local state only; spends no usage."""
    try:
        # The agents' own environment: a login that exists only in an environment variable (an API
        # key, a setup token) doesn't reach them, so it mustn't count here either.
        completed = run(["claude", "auth", "status", "--json"], capture_output=True, text=True, timeout=10,
                        check=False, env=child_environment(dict(os.environ)))
    except FileNotFoundError as error:
        raise ClaudeUnavailable(f"Claude Code isn't installed: {CLAUDE_INSTALL_URL}") from error
    except subprocess.TimeoutExpired as error:
        raise ClaudeUnavailable("`claude auth status` didn't answer in 10 s; try it in a terminal") from error
    try:
        return json.loads(completed.stdout).get("loggedIn") is True
    except (json.JSONDecodeError, AttributeError):
        return False


class ClaudeTimeout(RuntimeError):
    """Raised when a Claude call runs past its timeout."""


class ClaudeOutputUnreadable(RuntimeError):
    """Raised when a Claude call's stdout is not a JSON result document."""


@dataclass(frozen=True)
class AgentInvocation:
    """Everything one headless agent call needs."""

    prompt: str
    working_directory: Path
    settings_path: Path
    tools: tuple[str, ...]
    instructions_path: Path
    timeout_seconds: int


@dataclass(frozen=True)
class ClaudeResult:
    """The outcome of one headless agent call."""

    exit_code: int
    final_text: str
    is_error: bool
    is_usage_limit: bool
    raw: dict
    stderr_tail: str = ""


class ClaudeRunner(Protocol):
    """Runs one headless agent call and returns its result."""

    def run(self, invocation: AgentInvocation) -> ClaudeResult: ...


def build_claude_command(invocation: AgentInvocation) -> list[str]:
    """Return the argv for one call. The prompt is sent on stdin, never as an argument."""
    if not invocation.tools:
        raise ValueError("an agent call needs at least one tool")
    return [
        "claude",
        "-p",
        "--output-format",
        "json",
        "--restricted",
        "--strict-mcp-config",
        "--tools",
        ",".join(invocation.tools),
        "--settings",
        str(invocation.settings_path),
        "--permission-mode",
        "dontAsk",
        "--permission-prompts",
        "none",
        "--append-system-prompt-file",
        str(invocation.instructions_path),
    ]


_STDERR_TAIL_CHARACTERS = 2000


def parse_claude_output(exit_code: int, stdout: str, stderr: str = "") -> ClaudeResult:
    """Turn a call's exit code, stdout, and stderr into a `ClaudeResult`."""
    stderr_tail = stderr[-_STDERR_TAIL_CHARACTERS:]
    try:
        document = json.loads(stdout)
    except json.JSONDecodeError as error:
        raise ClaudeOutputUnreadable(
            f"stdout is not JSON: {stdout[:200]!r}; stderr: {stderr_tail!r}"
        ) from error
    if not isinstance(document, dict) or document.get("type") != "result":
        raise ClaudeOutputUnreadable(
            f"stdout is not a result document: {stdout[:200]!r}; stderr: {stderr_tail!r}"
        )

    final_text = document.get("result") or ""
    is_error = bool(document.get("is_error")) or exit_code != 0
    return ClaudeResult(
        exit_code=exit_code,
        final_text=final_text,
        is_error=is_error,
        is_usage_limit=is_error and _looks_like_usage_limit(document, final_text),
        raw=document,
        stderr_tail=stderr_tail,
    )


class CliClaudeRunner:
    """Runs agent calls with the real `claude` CLI."""

    def run(self, invocation: AgentInvocation) -> ClaudeResult:
        working_directory = invocation.working_directory.resolve()
        for required in (invocation.settings_path, invocation.instructions_path):
            if not required.is_file():
                raise FileNotFoundError(f"agent call needs {required}")
            # An agent could rewrite its own permissions or instructions if they lived in the repo.
            if required.resolve().is_relative_to(working_directory):
                raise ValueError(f"{required} must be outside the agent's working directory")
        try:
            completed = subprocess.run(
                build_claude_command(invocation),
                input=invocation.prompt,
                capture_output=True,
                text=True,
                cwd=invocation.working_directory,
                env=child_environment(dict(os.environ)),
                timeout=invocation.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ClaudeTimeout(
                f"claude call exceeded {invocation.timeout_seconds}s in {invocation.working_directory}"
            ) from error
        return parse_claude_output(completed.returncode, completed.stdout, completed.stderr)


def _looks_like_usage_limit(document: dict, final_text: str) -> bool:
    if document.get("api_error_status") == _RATE_LIMIT_STATUS:
        return True
    if "rate_limit" in str(document.get("api_error_type") or ""):
        return True
    return bool(_USAGE_LIMIT_MESSAGE.search(final_text))
