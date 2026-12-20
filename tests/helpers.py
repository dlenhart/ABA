"""Helpers for tests that need a target repo with a plan, or a real git repo."""

import re
import shutil
import subprocess
import yaml
from pathlib import Path


# --- plan fixtures ---

VALID_PLAN_FIXTURE = Path(__file__).parent / "fixtures" / "plans" / "valid"


def copy_valid_plan_repo(destination: Path, with_git: bool = True) -> Path:
    shutil.copytree(VALID_PLAN_FIXTURE, destination)
    if with_git:
        subprocess.run(["git", "init", "-q", str(destination)], check=True)
    return destination


def edit_plan(repo: Path, change) -> None:
    path = repo / "aba" / "plan.yaml"
    document = yaml.safe_load(path.read_text())
    change(document)
    path.write_text(yaml.safe_dump(document, sort_keys=False))


def approve_plan(repo: Path) -> None:
    from aba.plan import compute_plan_hash

    plan_hash = compute_plan_hash(repo)
    edit_plan(repo, lambda d: d.update(approved={"by": "tester", "at": "2026-12-14T10:00:00Z", "plan_hash": plan_hash}))


CHECKABLE_RUNNER_CONFIG = """\
// Stand-in runner configuration: names what `aba check` looks for.
const appUrl = process.env.ABA_APP_URL;
export default { reporter: [['junit', { outputFile: process.env.ABA_REPORT_PATH }]] };
"""


def make_checkable_repo(destination: Path) -> Path:
    """The valid plan plus a runner configuration: a repo `aba check` passes."""
    repo = copy_valid_plan_repo(destination)
    edit_plan(repo, lambda d: d["run"].update(acceptance_tests="npx playwright test -c tests/acceptance"))
    (repo / "tests" / "acceptance").mkdir(parents=True)
    (repo / "tests" / "acceptance" / "playwright.config.ts").write_text(CHECKABLE_RUNNER_CONFIG)
    return repo


def database_recipes() -> list[list[dict]]:
    """The `services` of every example in the planning skill's databases.md, in order."""
    text = (Path(__file__).parents[1] / "skills" / "plan" / "databases.md").read_text()
    return [yaml.safe_load(block)["services"] for block in re.findall(r"```yaml\n(services:.*?)```", text, re.DOTALL)]


# --- git fixtures ---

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
