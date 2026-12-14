"""Acceptance test for S1. Uses the packaged app at ABA_APP_URL when set; otherwise starts the app."""

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

APP = Path(__file__).parents[3] / "app.py"


def fetch(url: str, attempts: int = 50) -> str:
    for _ in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                return response.read().decode()
        except OSError:
            time.sleep(0.2)
    raise AssertionError(f"no answer from {url}")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture()
def app_url():
    if os.environ.get("ABA_APP_URL"):
        yield os.environ["ABA_APP_URL"]
        return
    port = free_port()
    server = subprocess.Popen([sys.executable, str(APP)], env={**os.environ, "PORT": str(port)})
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.terminate()
        server.wait(10)


@pytest.mark.parametrize("scenario", ["S1"])
def test_greets(app_url, scenario):
    assert fetch(app_url + "/") == "hello, world"
