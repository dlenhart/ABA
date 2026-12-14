"""Stage 5, verify: checks on what agents actually did."""

import hashlib
import json
import os
import re
import subprocess
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from aba.plan import Plan
from aba.policy_gate import ACCEPTANCE_TEST_DIRECTORY, Role
from aba.runtime import REPORTS_MOUNT, Workbench


# --- integrity ---
# Fingerprints of the paths agents must not change, so the driver can detect what prevention missed.
#
# The driver takes a snapshot before each agent step and compares after it, and must compare again
# before running any git command on the host: a changed `.git/config` can make git execute code.

ABSENT = "absent"

# Only the parts of `.git` that can make git run code or change what it does; objects and refs
# change with every legitimate commit.
GIT_EXECUTION_TARGETS: tuple[str, ...] = (".git/config", ".git/hooks", ".git/info")
INTEGRITY_TARGETS: tuple[str, ...] = (
    *GIT_EXECUTION_TARGETS,
    ".claude",
    "CLAUDE.md",
    "aba",
    "docs/architecture",
    "docs/product",
    "tests/acceptance",
)


def take_snapshot(repo_root: Path, targets: tuple[str, ...] = INTEGRITY_TARGETS) -> dict[str, str]:
    """Return a digest for each target path, or `ABSENT` if it doesn't exist."""
    resolved_repo_root = repo_root.resolve()
    return {target: _digest_path(resolved_repo_root / target) for target in targets}


def changed_paths(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Return the targets whose digest differs between two snapshots."""
    if before.keys() != after.keys():
        raise ValueError("snapshots cover different targets")
    return sorted(target for target in before if before[target] != after[target])


def _digest_path(path: Path) -> str:
    if not path.exists() and not path.is_symlink():
        return ABSENT
    digest = hashlib.sha256()
    if path.is_symlink() or path.is_file():
        _add_entry(digest, Path("."), path)
        return digest.hexdigest()
    for entry in _walk_without_following_symlinks(path):
        _add_entry(digest, entry.relative_to(path), entry)
    return digest.hexdigest()


def _walk_without_following_symlinks(directory: Path) -> list[Path]:
    entries: list[Path] = []
    for current, directory_names, file_names in os.walk(directory, followlinks=False):
        current_path = Path(current)
        entries += [current_path / name for name in directory_names + file_names]
    return sorted(entries)


def _add_entry(digest: "hashlib._Hash", relative_name: Path, entry: Path) -> None:
    # Symlinks are recorded by target, never followed: following one could read outside the repo
    # or hang on a device file.
    digest.update(relative_name.as_posix().encode())
    if entry.is_symlink():
        digest.update(b"\0symlink\0" + str(entry.readlink()).encode())
    elif entry.is_file():
        digest.update(b"\0file\0" + entry.read_bytes())
    else:
        digest.update(b"\0directory\0")


# --- integrity guard ---
# Holds the last trusted snapshot of the protected paths and checks against it.

class IntegrityViolation(RuntimeError):
    """Raised when protected paths changed without being allowed."""

    def __init__(self, changed: list[str]):
        super().__init__(f"protected paths changed unexpectedly: {', '.join(changed)}")
        self.changed = changed


class IntegrityGuard:
    """Baseline-and-compare over `aba.verify` targets.

    The orchestrator re-baselines (`accept_current`) only after verifying, and after its own writes.
    With a `trusted_store` (a file outside the repo), the git-execution part of every accepted
    baseline is saved, so a later run can tell whether git's own files changed while ABA wasn't
    watching, instead of trusting whatever is on disk at startup.
    """

    def __init__(self, repo_root: Path, trusted_store: Path | None = None):
        self._repo_root = repo_root.resolve()
        self._trusted_store = trusted_store
        self._baseline = take_snapshot(self._repo_root)

    def changed(self) -> list[str]:
        """Protected paths that differ from the baseline."""
        return changed_paths(self._baseline, take_snapshot(self._repo_root))

    def verify(self, allowed: frozenset[str] = frozenset()) -> None:
        unexpected = [path for path in self.changed() if path not in allowed]
        if unexpected:
            raise IntegrityViolation(unexpected)

    def accept_current(self) -> None:
        self._baseline = take_snapshot(self._repo_root)
        if self._trusted_store is not None:
            trusted = {target: self._baseline[target] for target in GIT_EXECUTION_TARGETS}
            self._trusted_store.parent.mkdir(parents=True, exist_ok=True)
            self._trusted_store.write_text(json.dumps(trusted, indent=2), encoding="utf-8")

    def verify_git_files_against_trusted_store(self) -> bool:
        """Compare git's own files with the last run's trusted record.

        Returns False when there is no record yet (first run). Raises `IntegrityViolation` when
        they differ.
        """
        if self._trusted_store is None or not self._trusted_store.is_file():
            return False
        trusted = json.loads(self._trusted_store.read_text(encoding="utf-8"))
        current = take_snapshot(self._repo_root, targets=GIT_EXECUTION_TARGETS)
        if trusted.keys() != current.keys():
            raise IntegrityViolation(sorted(set(trusted) ^ set(current)))
        differing = changed_paths(trusted, current)
        if differing:
            raise IntegrityViolation(differing)
        return True


# --- git config audit ---
# Checks a repo's git setup before the driver's first git command, when there's no trusted baseline.
#
# An allowlist, not a denylist: git keeps adding keys that run code or move the work tree
# (`core.worktree` sends `reset --hard` and `clean` to another directory), so only keys a fresh
# repository uses are accepted.

ALLOWED_GIT_CONFIG_KEYS: tuple[str, ...] = (
    r"core\.repositoryformatversion",
    r"core\.filemode",
    r"core\.logallrefupdates",
    r"core\.ignorecase",
    r"core\.precomposeunicode",
    r"core\.symlinks",
    r"core\.autocrlf",
    r"core\.bare",
    r"init\.defaultbranch",
    r"user\.name",
    r"user\.email",
    r"remote\.[^.]+\.url",
    r"remote\.[^.]+\.pushurl",
    r"remote\.[^.]+\.fetch",
    r"branch\.[^.]+\.remote",
    r"branch\.[^.]+\.merge",
    r"pull\.rebase",
    r"extensions\.objectformat",
)
_ALLOWED = re.compile("|".join(f"(?:{key})" for key in ALLOWED_GIT_CONFIG_KEYS))
_REQUIRED_VALUES = {"core.bare": "false"}


class UntrustedRepository(RuntimeError):
    """Raised when the repo's git setup could run code or redirect the driver's git commands."""


def find_dangerous_git_settings(repo_root: Path) -> list[str]:
    """Return every finding: a `.git` that isn't a plain directory, config keys outside the
    allowlist, required values that differ, and non-sample hooks. Reading never runs code."""
    git_directory = repo_root / ".git"
    if git_directory.is_symlink() or not git_directory.is_dir():
        return [".git is not a plain directory (a gitdir file or link can point anywhere)"]
    findings: list[str] = []
    config_path = git_directory / "config"
    if config_path.is_file():
        listing = subprocess.run(
            ["git", "config", "--file", str(config_path), "--list", "--null"],
            capture_output=True, check=True,
        ).stdout.decode()
        for entry in filter(None, listing.split("\0")):
            key, _, value = entry.partition("\n")
            key = key.lower()
            if not _ALLOWED.fullmatch(key):
                findings.append(f"git config {key} is not on ABA's allowlist")
            elif key in _REQUIRED_VALUES and value.lower() != _REQUIRED_VALUES[key]:
                findings.append(f"git config {key}={value} must be {_REQUIRED_VALUES[key]}")
    hooks = git_directory / "hooks"
    if hooks.is_dir():
        findings += [f"git hook {hook.name}" for hook in sorted(hooks.iterdir()) if not hook.name.endswith(".sample")]
    return findings


# --- step checks ---
# Which files each role may change in one step. A second layer behind the policy gate.

def check_step_changes(role: Role, item_id: str, changed: list[str], changed_files: list[str]) -> None:
    """Raise `IntegrityViolation` if this step changed anything its role may not.

    `changed` are integrity targets that changed; `changed_files` are repo paths git reports changed.
    """
    if role is Role.REVIEWER:
        if changed_files:
            raise IntegrityViolation(changed_files)
        return
    if role is Role.CODER:
        if changed:
            raise IntegrityViolation(changed)
        return
    if role is Role.QA:
        item_directory = f"{ACCEPTANCE_TEST_DIRECTORY}/{item_id}/"
        outside = [path for path in changed_files if not path.startswith(item_directory)]
        unexpected_targets = [path for path in changed if path != ACCEPTANCE_TEST_DIRECTORY]
        if outside or unexpected_targets:
            raise IntegrityViolation(unexpected_targets + outside)
        return
    raise ValueError(f"no step rules for role {role!r}")


# --- junit reports ---
# Reads JUnit XML, the one test-report format every supported toolchain can write.

class ReportUnreadable(ValueError):
    """Raised for a report that is malformed, unsafe, or contains no test cases."""


@dataclass(frozen=True)
class TestCase:
    __test__ = False  # not a pytest test class

    name: str
    outcome: Literal["passed", "failed", "skipped"]
    location: str = ""  # the test's file (JUnit `file`, else `classname`)


@dataclass(frozen=True)
class TestReport:
    __test__ = False

    cases: tuple[TestCase, ...]

    @property
    def ran(self) -> int:
        return sum(1 for case in self.cases if case.outcome != "skipped")

    @property
    def failed(self) -> int:
        return sum(1 for case in self.cases if case.outcome == "failed")


def parse_junit(xml_text: str) -> TestReport:
    # The report comes from agent-written test code: refuse entity tricks outright.
    if "<!doctype" in xml_text.lower() or "<!entity" in xml_text.lower():
        raise ReportUnreadable("report contains a DOCTYPE or ENTITY declaration")
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as error:
        raise ReportUnreadable(f"report is not valid XML: {error}") from error
    cases = tuple(_read_case(element) for element in root.iter("testcase"))
    if not cases:
        raise ReportUnreadable("report contains no test cases")
    return TestReport(cases)


def _read_case(element: ElementTree.Element) -> TestCase:
    class_name = element.get("classname", "")
    name = element.get("name", "")
    full_name = f"{class_name} {name}".strip()
    location = element.get("file") or class_name
    if element.find("failure") is not None or element.find("error") is not None:
        return TestCase(full_name, "failed", location)
    if element.find("skipped") is not None:
        return TestCase(full_name, "skipped", location)
    return TestCase(full_name, "passed", location)


# --- gates ---
# Verification gates: the orchestrator checks results itself instead of trusting agents' reports.

UNIT_REPORT = "unit.xml"
ACCEPTANCE_REPORT = "acceptance.xml"
GATE_TIMEOUT_SECONDS = 900
DENIAL_THRESHOLD = 3


@dataclass(frozen=True)
class GateResult:
    """A gate's verdict: `summary` is one line, `details` lists what failed."""

    passed: bool
    summary: str
    details: str


def run_unit_test_gate(workbench: Workbench, plan: Plan) -> GateResult:
    """Run the plan's unit tests; pass only if they exit 0, at least one ran, and none failed."""
    report, failure = _run_tests(workbench, plan.run.unit_tests, UNIT_REPORT, "unit tests")
    if failure:
        return failure
    return _judge(report, "unit tests", missing_scenarios=[], skipped_scenarios=[])


def run_acceptance_gate(workbench: Workbench, plan: Plan, scenario_ids: tuple[str, ...]) -> GateResult:
    """Run the acceptance suite; every scenario needs a passing test tagged `[<id>]` that lives in
    its owning item's `tests/acceptance/<item>/` folder (tests elsewhere are the coder's, not QA's)."""
    drift = check_playwright_version(workbench)
    if drift is not None:
        return drift
    report, failure = _run_tests(workbench, plan.run.acceptance_tests, ACCEPTANCE_REPORT, "acceptance tests")
    if failure:
        return failure
    owners = {scenario_id: item.id for item in plan.items for scenario_id in item.acceptance}
    missing, skipped = [], []
    for scenario_id in scenario_ids:
        tag = f"[{scenario_id}]"
        tagged = [
            case for case in report.cases
            if tag in case.name and _is_in_item_folder(case, owners[scenario_id])
        ]
        if not tagged:
            missing.append(scenario_id)
        elif any(case.outcome == "skipped" for case in tagged):
            skipped.append(scenario_id)
    return _judge(report, "acceptance tests", missing, skipped)


PLAYWRIGHT_VERSION_PROBE = (
    "node -e \"try { console.log(require('@playwright/test/package.json').version) } catch (error) {}\""
)


def check_playwright_version(workbench: Workbench) -> GateResult | None:
    """The image's browsers only work with one @playwright/test version. A mismatch fails every web
    test for a reason QA can't fix, so it's reported plainly for the coder, who owns dependencies.
    Returns None when the versions match or the app doesn't use @playwright/test."""
    probe = workbench.execute(PLAYWRIGHT_VERSION_PROBE, {}, 60)
    installed = probe.output_tail.strip().splitlines()[-1].strip() if probe.output_tail.strip() else ""
    if probe.exit_code != 0 or not installed:
        return None
    expected = workbench.execute("printenv ABA_PLAYWRIGHT_VERSION", {}, 30).output_tail.strip()
    if installed == expected:
        return None
    return GateResult(
        False,
        f"acceptance tests: @playwright/test is {installed}, but the workbench browsers are for {expected}",
        f"Pin @playwright/test to exactly {expected} in package.json (the coder owns dependencies).",
    )


def _is_in_item_folder(case: TestCase, item_id: str) -> bool:
    location = case.location.replace("\\", "/")
    if "/" not in location:
        # pytest reports a dotted module path (tests.acceptance.I1.test_x), not a file path.
        location = location.replace(".", "/")
    location = location.removeprefix("./").removeprefix(f"{ACCEPTANCE_TEST_DIRECTORY}/")
    return location.startswith(f"{item_id}/")


def check_denials(denied_tools: list[str]) -> GateResult:
    """Fail once a step reaches `DENIAL_THRESHOLD` permission denials."""
    count = len(denied_tools)
    summary = f"permission denials: {count} (limit {DENIAL_THRESHOLD})"
    if count >= DENIAL_THRESHOLD:
        return GateResult(False, summary, "denied tools: " + ", ".join(denied_tools))
    return GateResult(True, summary, "")


def _run_tests(workbench: Workbench, command: str, report_name: str, label: str) -> tuple[TestReport | None, GateResult | None]:
    workbench.clear_report(report_name)
    result = workbench.execute(
        command, {"ABA_REPORT_PATH": f"{REPORTS_MOUNT}/{report_name}"}, GATE_TIMEOUT_SECONDS
    )
    # The tests ran agent-written code: anything it left running (an app server the test runner
    # failed to stop) must not keep writing while the driver reads the report, checks, and commits.
    workbench.quiesce()
    if result.timed_out:
        return None, GateResult(False, f"{label}: timed out after {GATE_TIMEOUT_SECONDS}s", result.output_tail)
    if result.exit_code != 0:
        return None, GateResult(False, f"{label}: command exited {result.exit_code}", result.output_tail)
    report_text = workbench.read_report(report_name)
    if report_text is None:
        return None, GateResult(False, f"{label}: no report written to $ABA_REPORT_PATH", result.output_tail)
    try:
        return parse_junit(report_text), None
    except ReportUnreadable as error:
        return None, GateResult(False, f"{label}: report unreadable ({error})", result.output_tail)


def _judge(report: TestReport, label: str, missing_scenarios: list[str], skipped_scenarios: list[str]) -> GateResult:
    summary = f"{label}: {report.ran} ran, {report.failed} failed"
    problems: list[str] = []
    if report.ran == 0:
        problems.append("no tests ran (all skipped)")
    problems += [f"failed: {case.name}" for case in report.cases if case.outcome == "failed"]
    problems += [f"no test for scenario {scenario_id}" for scenario_id in missing_scenarios]
    problems += [f"skipped test for scenario {scenario_id}" for scenario_id in skipped_scenarios]
    return GateResult(not problems, summary, "\n".join(problems))
