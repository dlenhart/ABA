"""Acceptance runner configuration for a command-line app, written when the app was planned.
Agents can't change it: tests call the app only through `run_cli`, so how the
app is invoked is fixed by the plan, not by whoever writes the tests.

Run it with: <pytest> tests/acceptance -p no:cacheprovider --import-mode=importlib --junitxml=<the report path ABA sets>
"""

import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
# How to run the app from any folder; `{repo}` stands for the repo root. Raw and padded, so the
# command may contain quotes and backslashes as written.
COMMAND = r""" {{CLI_COMMAND}} """.strip()


@pytest.fixture()
def run_cli(tmp_path: Path) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Run the app with the given arguments in a fresh temporary folder. A nonzero exit is a result
    to assert on, not an error."""

    def run(*arguments: str, input: str | None = None, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        command = shlex.split(COMMAND.replace("{repo}", shlex.quote(str(REPO_ROOT)))) + list(arguments)
        return subprocess.run(command, cwd=tmp_path, input=input, capture_output=True, text=True,
                              timeout=timeout, check=False)

    return run
