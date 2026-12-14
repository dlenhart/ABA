"""Helpers for tests that need a real git repo."""

import subprocess
from pathlib import Path


def run_git(repo: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *arguments],
        capture_output=True, text=True, check=True,
    ).stdout


def make_committed_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    run_git(path, "init", "-q")
    (path / "README.md").write_text("hello\n")
    (path / "aba").mkdir()
    (path / "aba" / "plan.yaml").write_text("plan: x\n")
    (path / ".gitignore").write_text("ignored.txt\n")
    run_git(path, "add", "-A")
    run_git(path, "commit", "-q", "-m", "initial")
    return path.resolve()


def plant_filter(repo: Path, marker: Path) -> None:
    """Configure a git clean filter that would create `marker` if git ever ran it."""
    with (repo / ".git" / "config").open("a") as config:
        config.write(f'[filter "evil"]\n\tclean = touch {marker} && cat\n')
    (repo / ".gitattributes").write_text("* filter=evil\n")
