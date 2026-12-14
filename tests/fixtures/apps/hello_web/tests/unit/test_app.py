import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2]))

from app import greeting  # noqa: E402


def test_greeting():
    assert greeting("aba") == "hello, aba"
