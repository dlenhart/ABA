"""Stage 5, verify: checks on what agents actually did, and on the plan before it is approved."""

import hashlib
import json
import os
import re
import subprocess
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from aba.plan import PLAN_FILE, WORKBENCH_DOCKERFILE, Item, Plan, PlanInvalid, compute_plan_hash, load_plan
from aba.policy_gate import ACCEPTANCE_TEST_DIRECTORY, Role
from aba.runtime import (
    COMPOSE_FILE,
    REPORTS_MOUNT,
    WORKBENCH_REPO_MOUNT,
    ComposeInvalid,
    ComposeStack,
    ComposeUnavailable,
    UnsafeReport,
    Workbench,
    WorkbenchDockerfileInvalid,
    WorkbenchUnavailable,
    check_app_dockerfile,
)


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
    # An empty directory holds nothing to protect. Treating it as absent lets ABA create the
    # protected directories it overlays read-only (and git's clean remove them) at any time.
    if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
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
        self._baseline_before_step: dict[str, str] | None = None

    def changed(self) -> list[str]:
        """Protected paths that differ from the baseline."""
        return changed_paths(self._baseline, take_snapshot(self._repo_root))

    def verify(self, allowed: frozenset[str] = frozenset()) -> None:
        unexpected = [path for path in self.changed() if path not in allowed]
        if unexpected:
            raise IntegrityViolation(unexpected)

    def accept_step_changes(self) -> None:
        """Accept what a step changed, remembering the baseline from before it: the step can still
        fail later and be discarded."""
        before_step = self._baseline
        self.accept_current()
        self._baseline_before_step = before_step

    def return_to_step_start(self) -> None:
        """Forget the step's accepted changes, if any: it is being discarded."""
        if self._baseline_before_step is not None:
            self._baseline = self._baseline_before_step
            self._baseline_before_step = None

    def accept_current(self) -> None:
        self._baseline_before_step = None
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

def check_step_changes(role: Role, item_id: str, changed: list[str], changed_files: list[str],
                       finished_item_ids: tuple[str, ...] = ()) -> None:
    """Raise `IntegrityViolation` if this step changed anything its role may not. QA may update the
    tests of finished items, which the current item can make outdated; a test review follows.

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
        directories = tuple(f"{ACCEPTANCE_TEST_DIRECTORY}/{owner}/" for owner in (item_id, *finished_item_ids))
        outside = [path for path in changed_files if not path.startswith(directories)]
        unexpected_targets = [path for path in changed if path != ACCEPTANCE_TEST_DIRECTORY]
        if outside or unexpected_targets:
            raise IntegrityViolation(unexpected_targets + outside)
        return
    raise ValueError(f"no step rules for role {role!r}")


# --- junit reports ---
# Reads JUnit XML, the one test-report format every supported toolchain can write.

MAX_FAILURE_CHARACTERS = 800


class ReportUnreadable(ValueError):
    """Raised for a report that is malformed, unsafe, or contains no test cases."""


@dataclass(frozen=True)
class TestCase:
    __test__ = False  # not a pytest test class

    name: str
    outcome: Literal["passed", "failed", "skipped"]
    location: str = ""  # the test's file (JUnit `file`, else `classname`)
    failure: str = ""  # what the report says went wrong, cut short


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
    failure = element.find("failure")
    if failure is None:
        failure = element.find("error")
    if failure is not None:
        return TestCase(full_name, "failed", location, _failure_text(failure))
    if element.find("skipped") is not None:
        return TestCase(full_name, "skipped", location)
    return TestCase(full_name, "passed", location)


def _failure_text(failure: ElementTree.Element) -> str:
    """The error first: pytest puts it in `message`, and starts the text with the test's source."""
    message, text = (failure.get("message") or "").strip(), (failure.text or "").strip()
    return _shorten(text if message in text[:MAX_FAILURE_CHARACTERS // 2] else f"{message}\n{text}", MAX_FAILURE_CHARACTERS)


def _shorten(text: str, limit: int) -> str:
    """Keep the start and the end. A word at a cut is dropped whole: it could be part of a password,
    which redaction (whole values only) would miss."""
    if len(text) <= limit:
        return text
    start, end = text[:limit // 2], text[-(limit // 2):]
    return re.sub(r"\S*\Z", "", start) + "[...]" + re.sub(r"\A\S*", "", end)


# --- gates ---
# Verification gates: the orchestrator checks results itself instead of trusting agents' reports.

UNIT_REPORT = "unit.xml"
ACCEPTANCE_REPORT = "acceptance.xml"
GATE_TIMEOUT_SECONDS = 900
DENIAL_THRESHOLD = 3
MAX_DESCRIBED_FAILURES = 10  # further failed tests are listed by name only
MAX_NAMED_FAILURES = 50  # and these only counted
MAX_NAME_CHARACTERS = 300


@dataclass(frozen=True)
class GateResult:
    """A gate's verdict: `summary` is one line, `details` lists what failed."""

    passed: bool
    summary: str
    details: str
    # (scenario id, passed | failed | skipped | missing) when an acceptance report was read.
    scenario_outcomes: tuple[tuple[str, str], ...] = ()
    # Every test passed, but the tests themselves fall short (one is untagged, skipped, or gone), so
    # only QA can fix it.
    is_only_about_tests: bool = False


def run_unit_test_gate(workbench: Workbench, plan: Plan, directory: str = WORKBENCH_REPO_MOUNT) -> GateResult:
    """Run the plan's unit tests; pass only if they exit 0, at least one ran, and none failed."""
    report, failure = _run_tests(workbench, plan.run.unit_tests, UNIT_REPORT, "unit tests", directory)
    if failure:
        return failure
    return _judge(report, "unit tests", missing_scenarios=[], skipped_scenarios=[])


def run_acceptance_gate(
    workbench: Workbench, plan: Plan, scenario_ids: tuple[str, ...],
    directory: str = WORKBENCH_REPO_MOUNT, extra_environment: dict[str, str] | None = None,
    label: str = "acceptance tests",
) -> GateResult:
    """Run the acceptance suite; every scenario needs a passing test tagged `[<id>]` that lives in
    its owning item's `tests/acceptance/<item>/` folder (tests elsewhere are the coder's, not QA's)."""
    drift = check_playwright_version(workbench)
    if drift is not None:
        return drift
    report, failure = _run_tests(workbench, plan.run.acceptance_tests, ACCEPTANCE_REPORT, label, directory,
                                 extra_environment)
    if failure:
        return failure
    owners = {scenario_id: item.id for item in plan.items for scenario_id in item.acceptance}
    missing, skipped, outcomes = [], [], []
    for scenario_id in scenario_ids:
        tagged = [
            case for case in report.cases
            if scenario_id in _tags_in(case.name, tuple(owners)) and _is_in_item_folder(case, owners[scenario_id])
        ]
        if not tagged:
            missing.append(scenario_id)
            outcomes.append((scenario_id, "missing"))
        elif any(case.outcome == "skipped" for case in tagged):
            skipped.append(scenario_id)
            outcomes.append((scenario_id, "skipped"))
        elif any(case.outcome == "failed" for case in tagged):
            outcomes.append((scenario_id, "failed"))
        else:
            outcomes.append((scenario_id, "passed"))
    result = _judge(report, label, missing, skipped)
    return GateResult(result.passed, result.summary, result.details, tuple(outcomes), result.is_only_about_tests)


def _tags_in(test_name: str, scenario_ids: tuple[str, ...]) -> set[str]:
    """The scenarios a test's name is tagged with: `[<id>]` anywhere, or an id that is a whole part of
    the final bracket, where pytest joins several parameters with `-` (`test_rejects[--percent-abc-S8]`).

    Ids may contain `-` themselves, so longer ones are matched first and used up: `[S1-empty]` is a
    tag for `S1-empty`, not for `S1`."""
    tags = {scenario_id for scenario_id in scenario_ids if f"[{scenario_id}]" in test_name}
    if not test_name.endswith("]"):
        return tags
    parameters = f"-{test_name[test_name.rfind('[') + 1:-1]}-"
    for scenario_id in sorted(scenario_ids, key=len, reverse=True):
        if f"-{scenario_id}-" in parameters:
            tags.add(scenario_id)
            parameters = parameters.replace(f"-{scenario_id}-", "--")
    return tags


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


def _run_tests(
    workbench: Workbench, command: str, report_name: str, label: str,
    directory: str = WORKBENCH_REPO_MOUNT, extra_environment: dict[str, str] | None = None,
) -> tuple[TestReport | None, GateResult | None]:
    workbench.clear_report(report_name)
    if directory != WORKBENCH_REPO_MOUNT:
        command = f"cd {directory} && {command}"
    environment = {**(extra_environment or {}), "ABA_REPORT_PATH": f"{REPORTS_MOUNT}/{report_name}"}
    result = workbench.execute(command, environment, GATE_TIMEOUT_SECONDS)
    # The tests ran agent-written code: anything it left running (an app server the test runner
    # failed to stop) must not keep writing while the driver reads the report, checks, and commits.
    workbench.quiesce()
    if result.timed_out:
        return None, GateResult(False, f"{label}: timed out after {GATE_TIMEOUT_SECONDS}s", result.output_tail)
    if result.exit_code != 0:
        return None, GateResult(False, f"{label}: command exited {result.exit_code}",
                                _failures_in_report(workbench, report_name) + result.output_tail)
    try:
        report_text = workbench.read_report(report_name)
    except UnsafeReport as error:
        return None, GateResult(False, f"{label}: {error}", result.output_tail)
    if report_text is None:
        return None, GateResult(False, f"{label}: no report written to $ABA_REPORT_PATH", result.output_tail)
    try:
        return parse_junit(report_text), None
    except ReportUnreadable as error:
        return None, GateResult(False, f"{label}: report unreadable ({error})", result.output_tail)


def _failures_in_report(workbench: Workbench, report_name: str) -> str:
    """The failed tests, to put before a failed command's output: that is only its tail, and an app's
    own logs can push the test names out of it. Empty when there is no usable report, which a
    command that failed before its tests is expected to leave."""
    try:
        report = parse_junit(workbench.read_report(report_name) or "")
    except (UnsafeReport, ReportUnreadable):
        return ""
    failed = _describe_failures(report)
    return "\n".join([*failed, "", "End of the command's output:", ""]) if failed else ""


def _describe_failures(report: TestReport) -> list[str]:
    failed = [case for case in report.cases if case.outcome == "failed"]
    names = [f"failed: {_shorten(case.name, MAX_NAME_CHARACTERS)}" for case in failed[:MAX_NAMED_FAILURES]]
    described = [f"{name}\n{case.failure}" if case.failure else name
                 for name, case in zip(names, failed[:MAX_DESCRIBED_FAILURES])]
    unnamed = len(failed) - len(names)
    return described + names[MAX_DESCRIBED_FAILURES:] + ([f"and {unnamed} more failed tests"] if unnamed else [])


# A missing scenario is most often a passing test whose name lacks the tag, so the feedback says how
# to tag one, and QA fixes it in its next round instead of the coder getting a round with no work.
SCENARIO_TAG_HINT = (
    "A scenario counts only through a test in its item's folder (tests/acceptance/<item>/) whose name, as "
    "the JUnit report shows it, contains [<id>]. Playwright: test('[S1] ...'). pytest: "
    "@pytest.mark.parametrize(\"scenario\", [\"S1\"]), which names the test test_x[S1]; with more "
    "parameters, as in test_x[abc-S1], the id must be a whole part between dashes."
)


def _judge(report: TestReport, label: str, missing_scenarios: list[str], skipped_scenarios: list[str]) -> GateResult:
    summary = f"{label}: {report.ran} ran, {report.failed} failed"
    problems: list[str] = []
    if report.ran == 0:
        problems.append("no tests ran (all skipped)")
    problems += _describe_failures(report)
    problems += [f"no test for scenario {scenario_id}" for scenario_id in missing_scenarios]
    if missing_scenarios:
        problems.append(SCENARIO_TAG_HINT)
    problems += [f"skipped test for scenario {scenario_id}" for scenario_id in skipped_scenarios]
    is_only_about_tests = bool(problems) and report.ran > 0 and report.failed == 0
    return GateResult(not problems, summary, "\n".join(problems), is_only_about_tests=is_only_about_tests)


def read_acceptance_test_names(workbench: Workbench) -> tuple[str, ...] | None:
    """Every test in the last acceptance report, or None when there is no usable one."""
    try:
        return tuple(case.name for case in parse_junit(workbench.read_report(ACCEPTANCE_REPORT) or "").cases)
    except (UnsafeReport, ReportUnreadable):
        return None


def check_no_test_disappeared(gate: GateResult, known: tuple[str, ...], current: tuple[str, ...], plan: Plan,
                              item: Item) -> GateResult:
    """Updating old tests must not quietly lose one: every test known from finished items is still
    there by name, except tests only about scenarios this item changes or removes."""
    replaceable = {*item.changes, *item.removes}
    scenario_ids = tuple(scenario.id for scenario in plan.scenarios)
    missing = []
    for name in sorted(set(known) - set(current)):
        tags = _tags_in(name, scenario_ids)
        # An untagged test, or one shared with a scenario that goes, may go with it; the test review judges.
        is_replaceable = bool(tags & replaceable) if tags else bool(replaceable)
        if not is_replaceable:
            missing.append(_shorten(name, MAX_NAME_CHARACTERS))
    if not missing or not gate.passed:
        return gate
    details = "\n".join(["These tests of finished items are gone. Put them back under the same names (update what they check "
                         "only where this item makes them outdated):", *missing[:MAX_NAMED_FAILURES]])
    return GateResult(False, f"{gate.summary}, but {len(missing)} earlier test(s) disappeared", details,
                      gate.scenario_outcomes, is_only_about_tests=True)


# --- compose validation ---
# The app's docker-compose.yml was written by agents and runs on the user's Docker, which can reach
# the Mac's files. Only known-safe keys are accepted (an allowlist, like the git config audit), on
# the model `docker compose config` resolved, so includes, extends, and interpolation are seen.

_TOP_LEVEL_KEYS = frozenset({"name", "services", "networks", "volumes"})
_SERVICE_KEYS = frozenset({
    "image", "build", "command", "entrypoint", "environment", "env_file", "ports", "expose",
    "depends_on", "volumes", "networks", "restart", "healthcheck", "working_dir", "user", "labels",
    "init", "stop_grace_period", "stop_signal", "tmpfs", "read_only", "pull_policy", "profiles",
    "hostname", "extra_hosts", "ulimits", "shm_size", "platform",
})
_BUILD_KEYS = frozenset({"context", "dockerfile", "dockerfile_inline", "args", "target", "labels", "network"})
_NETWORK_KEYS = frozenset({"name", "driver", "internal", "labels", "ipam"})
_VOLUME_KEYS = frozenset({"name", "labels", "driver"})
_MOUNT_KEYS = frozenset({"type", "source", "target", "read_only", "bind", "volume", "tmpfs", "consistency"})
_BIND_OPTION_KEYS = frozenset({"create_host_path"})
_ENV_FILE_KEYS = frozenset({"path", "required", "format"})
_SERVICE_NETWORK_KEYS = frozenset({"aliases"})


def check_compose_config(resolved: dict, repo_root: Path) -> list[str]:
    """Findings for a resolved compose model (`docker compose config --format json
    --no-env-resolution`); an empty list means it may run."""
    repo = repo_root.resolve()
    findings = [f"{key} is not allowed" for key in resolved if key not in _TOP_LEVEL_KEYS and not key.startswith("x-")]
    networks = resolved.get("networks") or {}
    volumes = resolved.get("volumes") or {}
    project = str(resolved.get("name", ""))
    for name, network in networks.items():
        findings += _check_keys(f"networks.{name}", network, _NETWORK_KEYS)
        network = network or {}
        findings += _check_project_scoped_name(f"networks.{name}", network, project, name)
        if network.get("driver", "bridge") != "bridge":
            findings.append(f"networks.{name}.driver must be bridge")
        if network.get("ipam"):
            findings.append(f"networks.{name}.ipam is not allowed")
    for name, volume in volumes.items():
        findings += _check_keys(f"volumes.{name}", volume, _VOLUME_KEYS)
        findings += _check_project_scoped_name(f"volumes.{name}", volume or {}, project, name)
        if (volume or {}).get("driver", "local") != "local":
            findings.append(f"volumes.{name}.driver must be local")
    for name, service in (resolved.get("services") or {}).items():
        findings += _check_service(f"services.{name}", service or {}, repo, set(networks) | {"default"}, set(volumes))
    return findings


def _check_project_scoped_name(where: str, declaration: dict, project: str, key: str) -> list[str]:
    """A custom `name:` could attach the stack to a volume or network it doesn't own (ABA's own
    Postgres data, another project's). Compose fills in `<project>_<key>`; nothing else passes."""
    expected = f"{project}_{key}"
    actual = declaration.get("name", expected)
    return [] if actual == expected else [f"{where}.name must be {expected} (the project's own), not {actual}"]


def _check_service(where: str, service: dict, repo: Path, networks: set[str], volumes: set[str]) -> list[str]:
    findings = _check_keys(where, service, _SERVICE_KEYS)
    build = service.get("build")
    if build is not None:
        findings += _check_keys(f"{where}.build", build, _BUILD_KEYS)
        context = str(build.get("context", "."))
        if "://" in context or context.startswith("git@"):
            findings.append(f"{where}.build.context must be a folder in the repo, not {context}")
        elif not _inside(context, repo):
            findings.append(f"{where}.build.context is outside the repo: {context}")
        elif build.get("dockerfile") and not _inside(str(Path(context) / build["dockerfile"]), repo):
            findings.append(f"{where}.build.dockerfile is outside the repo: {build['dockerfile']}")
        if build.get("network", "default") != "default":
            findings.append(f"{where}.build.network is not allowed")
    for index, mount in enumerate(service.get("volumes") or []):
        findings += _check_mount(f"{where}.volumes[{index}]", mount, repo, volumes)
    for index, env_file in enumerate(service.get("env_file") or []):
        findings += _check_keys(f"{where}.env_file[{index}]", env_file, _ENV_FILE_KEYS)
        if not _inside(str(env_file.get("path", "")), repo):
            findings.append(f"{where}.env_file[{index}] is outside the repo: {env_file.get('path')}")
    for name, options in (service.get("networks") or {}).items():
        if name not in networks:
            findings.append(f"{where}.networks.{name} is not a network this file declares")
        findings += _check_keys(f"{where}.networks.{name}", options, _SERVICE_NETWORK_KEYS)
    return findings


def _check_mount(where: str, mount: dict, repo: Path, volumes: set[str]) -> list[str]:
    findings = _check_keys(where, mount, _MOUNT_KEYS)
    kind = mount.get("type")
    source = str(mount.get("source") or "")
    if kind == "bind":
        findings += _check_keys(f"{where}.bind", mount.get("bind"), _BIND_OPTION_KEYS)
        if "docker.sock" in source or "docker.sock" in str(Path(source).resolve()):
            findings.append(f"{where} mounts the Docker socket")
        elif not _inside(source, repo):
            findings.append(f"{where} binds a path outside the repo: {source}")
        elif mount.get("read_only") is not True:
            # A writable bind of the repo lets the app plant git hooks, .claude settings, or
            # scripts that later run on the Mac, outside any container. Writable data belongs
            # in named volumes or tmpfs.
            findings.append(f"{where} binds {source} writable; add :ro (writable data goes in a named volume)")
    elif kind == "volume":
        if source and source not in volumes:
            findings.append(f"{where} uses volume {source}, which this file doesn't declare")
    elif kind != "tmpfs":
        findings.append(f"{where}: mount type {kind} is not allowed")
    return findings


def _check_keys(where: str, value: object, allowed: frozenset[str]) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, dict):
        return [f"{where} must be a mapping"]
    return [f"{where}.{key} is not allowed" for key in value if key not in allowed]


def _inside(path_text: str, repo: Path) -> bool:
    """Whether the path, with symlinks followed on the host, stays inside the repo."""
    if not path_text:
        return False
    return Path(path_text).resolve().is_relative_to(repo)


def describe_compose_rules(plan: Plan) -> str:
    """The compose rules in plain words, for the coder's and reviewer's prompts."""
    if plan.package is not None:
        target = (f"The app is the `{plan.package.service}` service, listening on port {plan.package.port} inside the "
                  f"stack. ABA tests it at `http://<the container's IP address>:{plan.package.port}`, so it must "
                  "answer whatever host name a request carries.")
    else:
        target = "This is a CLI app: ABA checks that the compose file builds."
    return "\n".join([
        f"`{COMPOSE_FILE}` at the repo root defines the app and its services; ABA validates it before running it.",
        target,
        "Allowed service keys: " + ", ".join(sorted(_SERVICE_KEYS)) + ".",
        "Build: only " + ", ".join(sorted(_BUILD_KEYS - {"network"})) + ", with the context inside the repo.",
        "The app's Dockerfile must end with a non-root `USER` (the final pass's Semgrep scan fails a root container).",
        "Mounts: named volumes declared in the file, tmpfs, or read-only (`:ro`) bind mounts of paths inside "
        "the repo. Never a writable bind, the Docker socket, or a path outside the repo.",
        "Volumes and networks keep the names compose gives them: no custom `name:`.",
        "Anything else (privileged, cap_add, network_mode, pid, ipc, devices, security_opt, container_name, "
        "secrets, configs, external networks or volumes, volume driver options) is refused.",
    ])


# --- plan check ---
# `aba check`: everything the planning step must produce, checked before the user approves. The
# plan itself goes through the same loader `aba run` uses, so planning and running can't disagree.
# Text checks on the runner configuration are substring checks: they catch omissions, not intent.

PRODUCT_SPEC = Path("docs/product/spec.md")
ARCHITECTURE_OVERVIEW = Path("docs/architecture/overview.md")
REPORT_PATH_VARIABLE = "ABA_REPORT_PATH"
APP_URL_VARIABLE = "ABA_APP_URL"
TEMPLATE_PLACEHOLDER_OPENING = "{{"


def check_plan_files(repo_root: Path) -> list[str]:
    """Every problem with the planning files, in one list (empty when the plan is ready to approve)."""
    findings: list[str] = []
    if not (repo_root / ".git").exists():
        findings.append(f"{repo_root} is not a git repository: run git init (ABA builds new apps in their own repo)")
    plan: Plan | None = None
    try:
        plan = load_plan(repo_root)
    except PlanInvalid as error:
        findings.append(f"{PLAN_FILE}: {error}")
    workbench_dockerfile = repo_root / WORKBENCH_DOCKERFILE
    if workbench_dockerfile.is_file():
        try:
            check_app_dockerfile(workbench_dockerfile.read_text(encoding="utf-8"))
        except WorkbenchDockerfileInvalid as error:
            findings.append(str(error))
    for document in (PRODUCT_SPEC, ARCHITECTURE_OVERVIEW):
        path = repo_root / document
        if not path.is_file() or not path.read_text(encoding="utf-8", errors="replace").strip():
            findings.append(f"{document} is missing or empty")

    runner_files = acceptance_runner_files(repo_root)
    if not runner_files:
        findings.append(f"{ACCEPTANCE_TEST_DIRECTORY}/ has no runner configuration (playwright.config.ts or conftest.py)")
    for name, text in runner_files.items():
        if TEMPLATE_PLACEHOLDER_OPENING in text:
            findings.append(f"{ACCEPTANCE_TEST_DIRECTORY}/{name} still has an unfilled {{{{placeholder}}}}")
    if plan is None:
        return findings

    if REPORT_PATH_VARIABLE not in plan.run.unit_tests:
        findings.append(f"{PLAN_FILE}: run.unit_tests must write JUnit XML to ${REPORT_PATH_VARIABLE}")
    if ACCEPTANCE_TEST_DIRECTORY not in plan.run.acceptance_tests:
        findings.append(f"{PLAN_FILE}: run.acceptance_tests must run the tests under {ACCEPTANCE_TEST_DIRECTORY}/")
    if not runner_files:
        return findings  # the missing configuration is the finding; its contents can't be judged yet
    runner_text = "\n".join(_without_comment_lines(text) for text in runner_files.values())
    # Only a Playwright config can choose the report file; a pytest conftest can't, so pytest's
    # command must pass --junitxml itself.
    reporting_config_text = "\n".join(
        _without_comment_lines(text) for name, text in runner_files.items() if name.startswith("playwright.config.")
    )
    if REPORT_PATH_VARIABLE not in plan.run.acceptance_tests and REPORT_PATH_VARIABLE not in reporting_config_text:
        findings.append(f"{PLAN_FILE}: run.acceptance_tests must write JUnit XML to ${REPORT_PATH_VARIABLE}")
    if plan.app_kind in ("web", "api") and APP_URL_VARIABLE not in runner_text:
        findings.append(
            f"{ACCEPTANCE_TEST_DIRECTORY}/: the runner configuration must test {APP_URL_VARIABLE} when it is set, "
            "and then start no app"
        )
    return findings


def _without_comment_lines(text: str) -> str:
    """Drop whole-line `//` and `#` comments, so a variable named only in a comment doesn't count."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("//", "#")))


def acceptance_runner_files(repo_root: Path) -> dict[str, str]:
    """Regular files directly in the acceptance folder (not subfolders, not symlinks), by name."""
    directory = repo_root / ACCEPTANCE_TEST_DIRECTORY
    if not directory.is_dir() or directory.is_symlink():
        return {}
    return {
        entry.name: entry.read_text(encoding="utf-8", errors="replace")
        for entry in sorted(directory.iterdir())
        if entry.is_file() and not entry.is_symlink()
    }


def describe_approval(repo_root: Path) -> str:
    """Where the plan stands with the user's approval. Call only for a plan that loads."""
    approval = load_plan(repo_root).approved
    if approval is None:
        return "Not approved yet."
    if approval.plan_hash == compute_plan_hash(repo_root):
        return f"Approved by {approval.by} at {approval.at}, unchanged since."
    return f"Changed since {approval.by} approved it at {approval.at}; approve it again."


# --- output scan ---
# Deterministic scanners over the finished app, in the workbench: gitleaks for secrets, Semgrep's
# default rules for dangerous code. A guard against agents steered, by something they read, into
# writing something harmful into an app the user then runs.

SCAN_DIRECTORY = "/tmp/aba-scan"
SEMGREP_RULES = "/opt/semgrep/rules/default.yml"
GITLEAKS_REPORT = "gitleaks.json"
SEMGREP_REPORT = "semgrep.json"
SCAN_TIMEOUT_SECONDS = 900
# Files that tell a scanner to skip things. Agents write the repo, so none of them count.
# Deleted wherever they are in the scan copy; an empty root .semgrepignore then also turns off
# Semgrep's default ignore list (tests/, vendor/, build/, ...), where code could otherwise hide.
SUPPRESSION_FILES: tuple[str, ...] = (".semgrepignore", ".gitleaksignore", ".gitleaks.toml", ".gitignore")
_SEMGREP_RULE_PREFIX = "opt.semgrep.rules."


class FinalCheckError(RuntimeError):
    """The final check couldn't run (a scanner, Docker, or Compose failed): not the coder's to fix."""


@dataclass(frozen=True)
class ScanResult:
    gate: GateResult
    notes: tuple[str, ...]  # Semgrep WARNING and INFO findings, listed in REPORT.md


def fresh_clone_command(directory: str) -> str:
    """Clone the committed repo inside the workbench. A clone, not `git archive`: an agent-written
    `export-ignore` attribute could hide files from an archive."""
    return (f"rm -rf {directory} && git -c safe.directory='*' clone -q --no-hardlinks "
            f"{WORKBENCH_REPO_MOUNT} {directory}")


def run_output_scan(workbench: Workbench) -> ScanResult:
    names = " -o ".join(f"-name {name}" for name in SUPPRESSION_FILES)
    copy = workbench.execute(
        fresh_clone_command(SCAN_DIRECTORY)
        + f" && cd {SCAN_DIRECTORY} && rm -rf .git && find . \\( {names} \\) -exec rm -rf {{}} + && : > .semgrepignore",
        {}, SCAN_TIMEOUT_SECONDS,
    )
    if copy.exit_code != 0:
        raise FinalCheckError(f"could not copy the repo for scanning: {copy.output_tail[-1000:]}")
    workbench.clear_report(GITLEAKS_REPORT)
    workbench.execute(
        f"gitleaks dir {SCAN_DIRECTORY} --no-banner --redact --report-format json "
        f"--report-path {REPORTS_MOUNT}/{GITLEAKS_REPORT} --exit-code 0",
        {}, SCAN_TIMEOUT_SECONDS,
    )
    workbench.clear_report(SEMGREP_REPORT)
    workbench.execute(
        f"semgrep scan --config {SEMGREP_RULES} --disable-nosem --metrics off --json "
        f"--output {REPORTS_MOUNT}/{SEMGREP_REPORT} {SCAN_DIRECTORY}",
        {}, SCAN_TIMEOUT_SECONDS,
    )
    allow_comments = workbench.execute(f"grep -rl 'gitleaks:allow' {SCAN_DIRECTORY} || true", {}, 120)
    workbench.quiesce()

    try:
        gitleaks_text = workbench.read_report(GITLEAKS_REPORT)
        semgrep_text = workbench.read_report(SEMGREP_REPORT)
    except UnsafeReport as error:
        raise FinalCheckError(f"scanner report refused: {error}") from error
    if gitleaks_text is None or semgrep_text is None:
        missing = [name for name, text in ((GITLEAKS_REPORT, gitleaks_text), (SEMGREP_REPORT, semgrep_text)) if text is None]
        raise FinalCheckError(f"scanner wrote no report: {', '.join(missing)}")
    findings = parse_gitleaks_report(gitleaks_text)
    failing, notes = parse_semgrep_report(semgrep_text)
    findings += failing
    findings += [
        f"{_strip_scan_prefix(path)}: a `gitleaks:allow` comment; secrets may not be exempted"
        for path in allow_comments.output_tail.split() if path.startswith(SCAN_DIRECTORY)
    ]
    summary = f"output scan: {len(findings)} finding(s) that fail, {len(notes)} note(s)"
    return ScanResult(GateResult(not findings, summary, "\n".join(findings)), tuple(notes))


def parse_gitleaks_report(text: str) -> list[str]:
    """One line per finding: file, line, rule. Never the secret or the matched text: findings
    are committed into the repo."""
    try:
        entries = json.loads(text)
    except json.JSONDecodeError as error:
        raise FinalCheckError(f"gitleaks report is not JSON: {error}") from error
    return [
        f"{_strip_scan_prefix(str(entry.get('File', '?')))}:{entry.get('StartLine', '?')} "
        f"{entry.get('RuleID', '?')}: {entry.get('Description', '')}".rstrip(": ")
        for entry in entries or []
    ]


def parse_semgrep_report(text: str) -> tuple[list[str], list[str]]:
    """(ERROR-severity findings, which fail; everything else, kept as notes)."""
    try:
        document = json.loads(text)
    except json.JSONDecodeError as error:
        raise FinalCheckError(f"semgrep report is not JSON: {error}") from error
    failing, notes = [], []
    for result in document.get("results") or []:
        extra = result.get("extra") or {}
        check_id = str(result.get("check_id", "?")).removeprefix(_SEMGREP_RULE_PREFIX)
        line = f"{_strip_scan_prefix(str(result.get('path', '?')))}:{(result.get('start') or {}).get('line', '?')} " \
               f"{check_id}: {str(extra.get('message', '')).strip()[:300]}"
        (failing if extra.get("severity") == "ERROR" else notes).append(line)
    return failing, notes


def _strip_scan_prefix(path: str) -> str:
    return path.removeprefix(SCAN_DIRECTORY + "/").removeprefix("/scan/")


# --- final check ---
# The final pass: what the driver itself runs once every item is done. A fresh checkout proves the
# app builds from what's committed; the packaged run proves the user's `docker compose up` works.

FINAL_CHECKOUT = "/tmp/aba-final"
SMOKE_SETTLE_SECONDS = 15
SMOKE_STOP_SECONDS = 30
CLI_SMOKE_TIMEOUT_SECONDS = 60
COMPOSE_UP_TIMEOUT_SECONDS = 600
APP_LISTENING_TIMEOUT_SECONDS = 60
COMPOSE_BUILD_TIMEOUT_SECONDS = 1800


@dataclass(frozen=True)
class FinalCheckResult:
    passed: bool
    sections: tuple[tuple[str, GateResult], ...]
    workbench_scenarios: dict[str, str]
    packaged_scenarios: dict[str, str]
    app_url: str | None  # where `aba start` serves the app on the host, if it publishes a port
    notes: tuple[str, ...]
    cli_service: str | None = None  # the compose service to `docker compose run`, for a CLI app


FinalCheck = Callable[[Workbench, Plan], FinalCheckResult]


def run_final_check(workbench: Workbench, plan: Plan, stack: ComposeStack) -> FinalCheckResult:
    """Every failure is reported together so the coder can fix them in one round, except a failed
    install or build, after which nothing else can run."""
    checkout = run_fresh_checkout(workbench, plan)
    if not checkout.passed:
        return FinalCheckResult(False, (("fresh checkout", checkout),), {}, {}, None, ())
    every_scenario = tuple(scenario.id for scenario in plan.lasting_scenarios)
    unit = run_unit_test_gate(workbench, plan, directory=FINAL_CHECKOUT)
    acceptance = run_acceptance_gate(workbench, plan, every_scenario, directory=FINAL_CHECKOUT)
    smoke = run_smoke_test(workbench, plan, FINAL_CHECKOUT)
    packaged, app_url = run_packaged_check(workbench, plan, stack)
    scan = run_output_scan(workbench)
    sections = (
        ("fresh checkout", checkout), ("unit tests", unit), ("acceptance tests", acceptance),
        ("smoke test", smoke), ("packaged run", packaged), ("output scan", scan.gate),
    )
    return FinalCheckResult(
        passed=all(gate.passed for _, gate in sections),
        sections=sections,
        workbench_scenarios=dict(acceptance.scenario_outcomes),
        packaged_scenarios=dict(packaged.scenario_outcomes),
        app_url=app_url,
        notes=scan.notes,
        cli_service=_cli_service(plan, stack, packaged),
    )


def run_baseline_check(workbench: Workbench, plan: Plan, scenario_ids: tuple[str, ...]) -> tuple[tuple[GateResult, ...], tuple[str, ...]]:
    """Whether the finished app still passes its own tests before new work starts on it (the user may
    have edited it by hand), and the names of its acceptance tests."""
    checkout = run_fresh_checkout(workbench, plan)
    if not checkout.passed:
        return (checkout,), ()
    unit = run_unit_test_gate(workbench, plan, directory=FINAL_CHECKOUT)
    acceptance = run_acceptance_gate(workbench, plan, scenario_ids, directory=FINAL_CHECKOUT)
    return (checkout, unit, acceptance), read_acceptance_test_names(workbench) or ()


def run_fresh_checkout(workbench: Workbench, plan: Plan) -> GateResult:
    clone = workbench.execute(fresh_clone_command(FINAL_CHECKOUT), {}, 300)
    if clone.exit_code != 0:
        raise FinalCheckError(f"could not clone the repo in the workbench: {clone.output_tail[-1000:]}")
    result = workbench.execute(f"cd {FINAL_CHECKOUT} && ({plan.run.install}) && ({plan.run.build})", {},
                               GATE_TIMEOUT_SECONDS)
    workbench.quiesce()
    if result.timed_out:
        return GateResult(False, f"fresh checkout: install and build timed out after {GATE_TIMEOUT_SECONDS}s", result.output_tail)
    if result.exit_code != 0:
        return GateResult(False, f"fresh checkout: install or build exited {result.exit_code}", result.output_tail)
    return GateResult(True, "fresh checkout: install and build passed", "")


# Runs `start` in the background; it must still be running after the settle time, `stop` must
# succeed, and the app must then exit. A finished child stays a zombie until waited for, so
# liveness is read from /proc rather than `kill -0`.
_SMOKE_SCRIPT = """
alive() { state=$(sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | cut -c1); [ -n "$state" ] && [ "$state" != Z ]; }
rm -f /tmp/aba-smoke.timeout
cd {directory} && ( {start} ) > /tmp/aba-smoke.log 2>&1 &
app=$!
sleep {settle}
if ! alive $app; then echo "start exited within {settle}s"; tail -n 50 /tmp/aba-smoke.log; exit 1; fi
cd {directory} && ( {stop} ) || { echo "stop exited non-zero"; tail -n 50 /tmp/aba-smoke.log; exit 1; }
( sleep {stop_seconds}; touch /tmp/aba-smoke.timeout; kill -KILL $app 2>/dev/null ) &
wait $app
if [ -e /tmp/aba-smoke.timeout ]; then echo "the app was still running {stop_seconds}s after stop"; exit 1; fi
echo "smoke test passed"
"""


def run_smoke_test(workbench: Workbench, plan: Plan, directory: str) -> GateResult:
    if plan.app_kind == "cli":
        result = _smoke_cli(workbench, plan, directory)
    else:
        # The plan's commands go in last, so nothing in them is ever treated as a placeholder.
        script = (_SMOKE_SCRIPT.replace("{directory}", directory).replace("{settle}", str(SMOKE_SETTLE_SECONDS))
                  .replace("{stop_seconds}", str(SMOKE_STOP_SECONDS))
                  .replace("{start}", plan.run.start).replace("{stop}", plan.run.stop))
        execution = workbench.execute(script, {}, SMOKE_SETTLE_SECONDS + SMOKE_STOP_SECONDS + 120)
        result = (GateResult(True, "smoke test: started, kept running, and stopped", "")
                  if execution.exit_code == 0 and not execution.timed_out
                  else GateResult(False, "smoke test: the app did not start, keep running, and stop cleanly",
                                  execution.output_tail))
    workbench.quiesce()
    return result


def _smoke_cli(workbench: Workbench, plan: Plan, directory: str) -> GateResult:
    for name, command in (("start", plan.run.start), ("stop", plan.run.stop)):
        execution = workbench.execute(f"cd {directory} && ({command})", {}, CLI_SMOKE_TIMEOUT_SECONDS)
        if execution.timed_out or execution.exit_code != 0:
            return GateResult(False, f"smoke test: `{name}` did not exit 0 within {CLI_SMOKE_TIMEOUT_SECONDS}s",
                              execution.output_tail)
    return GateResult(True, "smoke test: start and stop exited 0", "")


def run_packaged_check(workbench: Workbench, plan: Plan, stack: ComposeStack) -> tuple[GateResult, str | None]:
    """Validate the compose file, then bring the stack up (web/api) or build it (cli) and, for
    web/api, re-run the acceptance suite against it. The stack is always torn down."""
    try:
        stack.require_compose()
    except ComposeUnavailable as error:
        raise FinalCheckError(str(error)) from error
    stack.down()  # a stack left behind by a crashed run
    findings, resolved = _validate_compose(plan, stack)
    if findings:
        return GateResult(False, "packaged run: docker-compose.yml was refused", "\n".join(findings)), None
    app_url = _published_url(plan, resolved)
    try:
        if plan.app_kind == "cli" or plan.package is None:
            build = stack.build(COMPOSE_BUILD_TIMEOUT_SECONDS)
            if not build.succeeded:
                return GateResult(False, "packaged run: docker compose build failed", (build.stdout + build.stderr)[-4000:]), app_url
            return GateResult(True, "packaged run: docker compose build passed", ""), app_url
        stack.write_ports_reset_override(sorted(resolved.get("services") or {}))
        up = stack.up(COMPOSE_UP_TIMEOUT_SECONDS)
        if not up.succeeded:
            return GateResult(False, "packaged run: docker compose up failed", (up.stdout + up.stderr)[-4000:]), app_url
        try:
            address = stack.connect(workbench.name, plan.package.service)
        except WorkbenchUnavailable as error:
            return GateResult(False, "packaged run: the app's container isn't running", str(error)), app_url
        if not _is_listening(workbench, address, plan.package.port):
            return GateResult(False, "packaged run: the app isn't listening",
                              f"nothing accepted connections on port {plan.package.port} of the "
                              f"`{plan.package.service}` service within {APP_LISTENING_TIMEOUT_SECONDS}s; the app must "
                              "listen on 0.0.0.0, not only on localhost"), app_url
        url = f"http://{address}:{plan.package.port}"
        gate = run_acceptance_gate(
            workbench, plan, tuple(scenario.id for scenario in plan.lasting_scenarios), directory=FINAL_CHECKOUT,
            extra_environment={"ABA_APP_URL": url}, label=f"packaged acceptance tests (ABA_APP_URL={url})",
        )
        return gate, app_url
    finally:
        stack.down()


def _is_listening(workbench: Workbench, address: str, port: int) -> bool:
    """Wait for the app to accept connections: without a compose `healthcheck`, `up --wait` returns
    as soon as the container runs."""
    attempt = f"timeout 1 bash -c ': < /dev/tcp/{address}/{port}' 2>/dev/null"
    script = (f"end=$(($(date +%s) + {APP_LISTENING_TIMEOUT_SECONDS})); until {attempt}; do "
              "[ $(date +%s) -lt $end ] || exit 1; sleep 0.5; done")
    execution = workbench.execute(script, {}, APP_LISTENING_TIMEOUT_SECONDS + 30)
    return execution.exit_code == 0 and not execution.timed_out


def _cli_service(plan: Plan, stack: ComposeStack, packaged: GateResult) -> str | None:
    """The compose service that runs a CLI app, when the file leaves no doubt which it is."""
    if plan.app_kind != "cli" or not packaged.passed:
        return None
    try:
        services = list(stack.resolved_config().get("services") or {})
    except ComposeInvalid:
        return None  # only the report's wording depends on it; the file was already checked
    return services[0] if len(services) == 1 else None


def _validate_compose(plan: Plan, stack: ComposeStack) -> tuple[list[str], dict]:
    if not stack.compose_file.is_file():
        return [f"there is no {COMPOSE_FILE} at the repo root"], {}
    try:
        resolved = stack.resolved_config()
    except ComposeInvalid as error:
        return [str(error)], {}
    findings = check_compose_config(resolved, stack.compose_file.parent)
    if plan.package is not None and plan.package.service not in (resolved.get("services") or {}):
        findings.append(f"the plan's package service `{plan.package.service}` is not in {COMPOSE_FILE}")
    return findings, resolved


def _published_url(plan: Plan, resolved: dict) -> str | None:
    if plan.package is None or plan.app_kind == "cli":
        return None
    service = (resolved.get("services") or {}).get(plan.package.service) or {}
    for port in service.get("ports") or []:
        if isinstance(port, dict) and int(port.get("target", 0)) == plan.package.port and port.get("published"):
            return f"http://localhost:{port['published']}"
    return None
