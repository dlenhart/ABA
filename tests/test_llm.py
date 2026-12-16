import os
import subprocess
from pathlib import Path

import pytest

from aba.llm import (
    AgentInvocation,
    ClaudeOutputUnreadable,
    ClaudeUnavailable,
    build_claude_command,
    child_environment,
    is_claude_signed_in,
    parse_claude_output,
)


FIXTURES = Path(__file__).parent / "fixtures" / "claude_output"


def invocation(**overrides) -> AgentInvocation:
    values = dict(
        prompt="-- a prompt that starts like a flag",
        working_directory=Path("/repo"),
        settings_path=Path("/tmp/settings.json"),
        tools=("Read", "Bash"),
        instructions_path=Path("/tmp/instructions.md"),
        timeout_seconds=60,
    )
    values.update(overrides)
    return AgentInvocation(**values)


def flag_value(command: list[str], flag: str) -> str:
    return command[command.index(flag) + 1]


def test_command_has_print_json_and_settings():
    command = build_claude_command(invocation())
    assert command[:2] == ["claude", "-p"]
    assert flag_value(command, "--output-format") == "json"
    assert flag_value(command, "--settings") == "/tmp/settings.json"
    assert flag_value(command, "--append-system-prompt-file") == "/tmp/instructions.md"
    assert flag_value(command, "--tools") == "Read,Bash"


def test_command_never_skips_permissions():
    command = build_claude_command(invocation())
    assert "--dangerously-skip-permissions" not in command
    assert "--allow-dangerously-skip-permissions" not in command
    assert "bypassPermissions" not in command
    assert flag_value(command, "--permission-mode") == "dontAsk"
    assert flag_value(command, "--permission-prompts") == "none"


def test_command_includes_plugin_isolation():
    command = build_claude_command(invocation())
    assert "--restricted" in command
    assert "--strict-mcp-config" in command


def test_prompt_is_not_an_argument():
    assert not any("a prompt that starts like a flag" in part for part in build_claude_command(invocation()))


def test_command_rejects_empty_tools():
    with pytest.raises(ValueError):
        build_claude_command(invocation(tools=()))


def test_parse_success_fixture():
    result = parse_claude_output(0, (FIXTURES / "success.json").read_text())
    assert result.exit_code == 0
    assert result.is_error is False
    assert result.is_usage_limit is False
    assert result.final_text.startswith("1) No.")


def test_parse_usage_limit_fixture():
    result = parse_claude_output(1, (FIXTURES / "usage_limit.synthetic.json").read_text())
    assert result.is_error is True
    assert result.is_usage_limit is True


def test_parse_error_fixture_is_not_usage_limit():
    result = parse_claude_output(1, (FIXTURES / "error.json").read_text())
    assert result.is_error is True
    assert result.is_usage_limit is False


def test_usage_limit_message_alone_is_recognized():
    stdout = '{"type": "result", "is_error": true, "result": "You\'ve hit your weekly limit"}'
    assert parse_claude_output(1, stdout).is_usage_limit is True


def test_usage_limit_text_in_successful_answer_is_ignored():
    stdout = '{"type": "result", "is_error": false, "result": "Users hit your rate limit page"}'
    assert parse_claude_output(0, stdout).is_usage_limit is False


def test_nonzero_exit_is_an_error_even_if_json_says_otherwise():
    stdout = '{"type": "result", "is_error": false, "result": "ok"}'
    assert parse_claude_output(1, stdout).is_error is True


@pytest.mark.parametrize("stdout", ["", "not json", "[]", '{"type": "assistant"}'])
def test_parse_non_result_raises(stdout):
    with pytest.raises(ClaudeOutputUnreadable):
        parse_claude_output(0, stdout)


def test_child_environment_drops_secrets_and_keeps_login_variables():
    from aba.llm import child_environment

    parent = {"HOME": "/Users/me", "PATH": "/bin", "USER": "me", "GITHUB_TOKEN": "secret",
              "SSH_AUTH_SOCK": "/tmp/agent", "CLAUDE_CODE_MESSAGING_TOKEN": "t"}
    environment = child_environment(parent)
    assert environment["HOME"] == "/Users/me"
    assert environment["PATH"] == "/bin"
    assert "GITHUB_TOKEN" not in environment
    assert "SSH_AUTH_SOCK" not in environment
    assert "CLAUDE_CODE_MESSAGING_TOKEN" not in environment
    assert environment["CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS"] == "0"


def test_unreadable_output_includes_stderr():
    with pytest.raises(ClaudeOutputUnreadable, match="login expired"):
        parse_claude_output(1, "", "Error: login expired, run claude /login")


def test_settings_inside_repo_refused(tmp_path, monkeypatch):

    from aba.llm import CliClaudeRunner

    repo = tmp_path / "repo"
    repo.mkdir()
    settings = repo / "settings.json"
    settings.write_text("{}")
    instructions = tmp_path / "instructions.md"
    instructions.write_text("x")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("claude must not be started"))
    with pytest.raises(ValueError, match="outside"):
        CliClaudeRunner().run(invocation(working_directory=repo, settings_path=settings, instructions_path=instructions))


# --- sign-in check ---


def _auth_status(stdout: str):
    return lambda *arguments, **options: subprocess.CompletedProcess(arguments[0], 0, stdout, "")


def test_signed_in_reads_logged_in():
    assert is_claude_signed_in(_auth_status('{"loggedIn": true, "email": "x"}')) is True
    assert is_claude_signed_in(_auth_status('{"loggedIn": false}')) is False
    assert is_claude_signed_in(_auth_status("not json")) is False
    assert is_claude_signed_in(_auth_status("[]")) is False


def test_signed_in_names_the_install_when_claude_is_missing():
    def missing(*arguments, **options):
        raise FileNotFoundError("claude")
    with pytest.raises(ClaudeUnavailable, match="claude.com/claude-code"):
        is_claude_signed_in(missing)


def test_signed_in_check_sees_only_what_agents_see(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-for-agents")
    seen = {}

    def status(*arguments, **options):
        seen.update(options["env"])
        return subprocess.CompletedProcess(arguments[0], 0, '{"loggedIn": true}', "")
    is_claude_signed_in(status)
    assert "ANTHROPIC_API_KEY" not in seen
    assert seen == child_environment(dict(os.environ))


def test_signed_in_check_that_hangs_is_reported():
    def hangs(*arguments, **options):
        raise subprocess.TimeoutExpired(arguments[0], 10)
    with pytest.raises(ClaudeUnavailable, match="didn't answer"):
        is_claude_signed_in(hangs)
