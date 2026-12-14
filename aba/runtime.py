"""Stage 4, runtime: the workbench port and its Docker adapter, read-only mounts, the image recipe,
backing services, and the session that starts and tears all of it down."""

import hashlib
import os
import re
import secrets
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from aba.plan import WORKBENCH_DOCKERFILE
from aba.policy_gate import (
    ACCEPTANCE_TEST_DIRECTORY,
    InvalidPolicyInput,
    PROTECTED_PATHS,
    WORKBENCH_NAME_PATTERN,
)

if TYPE_CHECKING:  # repository.py imports this module, so the type is only named here
    from aba.plan import Plan, Service
    from aba.repository import ControlDirectory


# --- workbench ---
# The workbench port: how the orchestrator runs commands in the app's container.
#
# `DockerWorkbench` below is the real adapter; tests use `tests.fakes.FakeWorkbench`.

REPORTS_MOUNT = "/aba-reports"
_SLUG_MAXIMUM_LENGTH = 40


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    output_tail: str
    timed_out: bool


class Workbench(Protocol):
    """A running workbench container for one target repo."""

    name: str

    def execute(self, command: str, environment: dict[str, str], timeout_seconds: int) -> CommandResult:
        """Run a shell command in the repo mount; never raises for a failing command."""

    def read_report(self, report_name: str) -> str | None:
        """Text of `<REPORTS_MOUNT>/<report_name>`, or None if absent."""

    def clear_report(self, report_name: str) -> None:
        """Delete `<REPORTS_MOUNT>/<report_name>` if present."""

    def quiesce(self) -> None:
        """Stop every process an agent or a test left running, so nothing writes between checks."""

    def ensure_running(self) -> None:
        """Make sure the workbench is up, restarting it once if needed; raises `WorkbenchUnavailable`."""


class WorkbenchUnavailable(RuntimeError):
    """Raised when the workbench container is missing, stopped, or Docker can't be reached."""


def repo_identity(repo_root: Path) -> str:
    """`<slug>-<fingerprint>`: the folder name for people, plus 8 hex of the directory's device and
    inode so two repos both called `app` never share containers, volumes, or credentials, and
    case variants of one path (`~/Desktop/app`, `~/desktop/app`) stay one repo."""
    resolved = repo_root.resolve()
    slug = re.sub(r"[^a-z0-9]+", "-", resolved.name.lower()).strip("-")[:_SLUG_MAXIMUM_LENGTH].strip("-")
    if not slug:
        raise ValueError(f"can't derive a name from {repo_root.name!r}")
    status = resolved.stat()
    fingerprint = hashlib.sha256(f"{status.st_dev}:{status.st_ino}".encode()).hexdigest()[:8]
    return f"{slug}-{fingerprint}"


def workbench_name_for(repo_root: Path) -> str:
    """`aba-<repo identity>-workbench`; every other Docker name for the repo derives from it."""
    name = f"aba-{repo_identity(repo_root)}-workbench"
    if not WORKBENCH_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"derived workbench name {name!r} is invalid")
    return name


# --- workbench mounts ---
# Docker mount arguments that keep protected paths read-only inside the workbench.
#
# Agents may run any command through `docker exec` into the workbench, as root. Without these
# read-only overlays that would bypass every Edit/Write deny rule: e.g. writing a git filter into
# `.git/config`, which the driver's next host-side `git` call would execute on the Mac.
#
# Read-only overlays can't protect a single file on a case-insensitive disk (writing `claude.md`
# reaches `CLAUDE.md` through the writable repo mount), so file entries also rely on the integrity
# check in `aba.verify`.

WORKBENCH_REPO_MOUNT = "/workspace"
READ_ONLY_IN_WORKBENCH: tuple[str, ...] = (*PROTECTED_PATHS, ACCEPTANCE_TEST_DIRECTORY)
PROTECTED_FILES: frozenset[str] = frozenset({"CLAUDE.md"})


def prepare_protected_directories(repo_root: Path) -> None:
    """Create missing protected directories so each can be mounted read-only.

    A protected directory that doesn't exist can't be overlaid, and an agent could then create it
    through the writable repo mount (e.g. plant `.claude/settings.json`).
    """
    resolved_repo_root = _require_mountable_repo(repo_root)
    for relative_path in READ_ONLY_IN_WORKBENCH:
        if relative_path in PROTECTED_FILES:
            continue
        (resolved_repo_root / relative_path).mkdir(parents=True, exist_ok=True)


def workbench_mount_arguments(repo_root: Path) -> list[str]:
    """Return `docker run` arguments: the repo read-write, each existing protected path read-only."""
    resolved_repo_root = _require_mountable_repo(repo_root)
    arguments = ["--mount", f"type=bind,src={resolved_repo_root},dst={WORKBENCH_REPO_MOUNT}"]
    for relative_path in READ_ONLY_IN_WORKBENCH:
        source = resolved_repo_root / relative_path
        if not source.exists():
            if relative_path in PROTECTED_FILES:
                continue  # the integrity check catches it being created
            raise InvalidPolicyInput(
                f"protected directory missing, call prepare_protected_directories first: {source}"
            )
        arguments += [
            "--mount",
            f"type=bind,src={source},dst={WORKBENCH_REPO_MOUNT}/{relative_path},readonly",
        ]
    return arguments


def _require_mountable_repo(repo_root: Path) -> Path:
    if not repo_root.exists():
        raise InvalidPolicyInput(f"repo does not exist: {repo_root}")
    resolved = repo_root.resolve()
    if not (resolved / ".git").is_dir():
        raise InvalidPolicyInput(f"repo has no .git directory: {resolved}")
    # `--mount` is comma-separated, so a comma in the path would change what gets mounted.
    if "," in str(resolved):
        raise InvalidPolicyInput(f"repo path can't contain a comma: {resolved}")
    return resolved


# --- docker client ---
# Port over the `docker` CLI. ABA, never an agent, makes every Docker call.

_PASSED_THROUGH = ("HOME", "PATH", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG")
_DAEMON_UNREACHABLE = "Cannot connect to the Docker daemon"


class DockerUnavailable(RuntimeError):
    """Raised when the Docker daemon can't be reached."""


@dataclass(frozen=True)
class DockerResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool

    @property
    def succeeded(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


class DockerClient(Protocol):
    """Runs one `docker` command and reports how it went; a failing command never raises."""

    def run(self, arguments: list[str], timeout_seconds: int, stdin: str | None = None) -> DockerResult: ...


class CliDockerClient:
    def run(self, arguments: list[str], timeout_seconds: int, stdin: str | None = None) -> DockerResult:
        environment = {name: os.environ[name] for name in _PASSED_THROUGH if name in os.environ}
        try:
            completed = subprocess.run(
                ["docker", *arguments], input=stdin, capture_output=True, text=True,
                timeout=timeout_seconds, env=environment, check=False,
            )
        except subprocess.TimeoutExpired as error:
            return DockerResult(124, _text(error.stdout), _text(error.stderr), timed_out=True)
        if completed.returncode != 0 and _DAEMON_UNREACHABLE in completed.stderr:
            raise DockerUnavailable(completed.stderr.strip())
        return DockerResult(completed.returncode, completed.stdout, completed.stderr, timed_out=False)


def _text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    return value.decode(errors="replace") if isinstance(value, bytes) else value


# --- image recipe ---
PLAYWRIGHT_VERSION = "1.66.0"
BASE_IMAGE = f"mcr.microsoft.com/playwright:v{PLAYWRIGHT_VERSION}-noble"
WORKBENCH_DIRECTORY = Path(__file__).parents[1] / "workbench"
IMAGE_REPOSITORY = "aba-workbench"


# The workbench image for an app: ABA's base Dockerfile, then the app's own
# `aba/workbench.Dockerfile` (written during planning, approved with the plan) appended to it.


class WorkbenchDockerfileInvalid(ValueError):
    """Raised for an app workbench Dockerfile ABA can't safely append to its base."""


@dataclass(frozen=True)
class ImageRecipe:
    """A complete Dockerfile and the content-addressed tag it builds to."""

    dockerfile: str
    tag: str


ALLOWED_APP_INSTRUCTIONS = frozenset({"RUN", "COPY", "ADD", "ARG", "ENV", "WORKDIR", "LABEL"})
# Variables that would change what ABA's gates run or where the browsers are.
_PROTECTED_ENVIRONMENT = re.compile(r"^(ABA_\w*|PLAYWRIGHT_BROWSERS_PATH|PYTEST_ADDOPTS|NODE_OPTIONS)$")


def check_app_dockerfile(text: str) -> None:
    """The app's additions may install things, nothing more. Continuation lines are joined first,
    so an instruction split across lines (`FR\\` / `OM alpine`) is still seen whole. Anything that
    changes how the container runs (FROM, ENTRYPOINT, CMD, USER, HEALTHCHECK, SHELL, VOLUME,
    ONBUILD, STOPSIGNAL, EXPOSE) is refused; ABA also pins those at `docker run`."""
    logical = re.sub(r"\\[ \t]*\r?\n", "", text)
    for line in logical.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        instruction = stripped.split(None, 1)[0].upper()
        if instruction not in ALLOWED_APP_INSTRUCTIONS:
            raise WorkbenchDockerfileInvalid(
                f"{WORKBENCH_DOCKERFILE} may only use {', '.join(sorted(ALLOWED_APP_INSTRUCTIONS))}; found {instruction}"
            )
        if instruction == "COPY" and "--from=" not in stripped:
            raise WorkbenchDockerfileInvalid(f"{WORKBENCH_DOCKERFILE}: COPY must copy from an image (--from=); there is no build context")
        if instruction == "ENV":
            for key in re.findall(r"(\w+)=", stripped) or stripped.split()[1:2]:
                if _PROTECTED_ENVIRONMENT.match(key):
                    raise WorkbenchDockerfileInvalid(f"{WORKBENCH_DOCKERFILE} may not set {key}")


def image_recipe(repo_root: Path) -> ImageRecipe:
    """ABA's base plus the app's workbench instructions, if the plan has any.

    The app's file must not contain FROM: it extends ABA's base (Playwright, browsers, git, service
    clients) rather than replacing it. The build has no context directory, so it installs from the
    network or copies from images (`COPY --from=...`), never from the repo.
    """
    base = (WORKBENCH_DIRECTORY / "base.Dockerfile").read_text(encoding="utf-8")
    if f"FROM {BASE_IMAGE}" not in base:
        raise WorkbenchDockerfileInvalid(f"base.Dockerfile must start FROM {BASE_IMAGE}")
    parts = [base]
    if f"ABA_PLAYWRIGHT_VERSION={PLAYWRIGHT_VERSION}" not in base:
        raise WorkbenchDockerfileInvalid(f"base.Dockerfile must set ABA_PLAYWRIGHT_VERSION={PLAYWRIGHT_VERSION}")
    app_dockerfile = repo_root / WORKBENCH_DOCKERFILE
    if app_dockerfile.is_file():
        text = app_dockerfile.read_text(encoding="utf-8")
        check_app_dockerfile(text)
        parts.append(f"# --- {WORKBENCH_DOCKERFILE} ---\n{text}")
    dockerfile = "\n".join(part.rstrip() + "\n" for part in parts)
    digest = hashlib.sha256(dockerfile.encode()).hexdigest()[:12]
    return ImageRecipe(dockerfile=dockerfile, tag=f"{IMAGE_REPOSITORY}:{digest}")


# --- backing services ---
# Postgres and Redis run as their own containers on a private network that only ABA's containers
# join. They publish no ports to the host. Data lives in named volumes so it survives between runs.

SERVICE_STARTUP_TIMEOUT_SECONDS = 60
POSTGRES_USER = "aba"
POSTGRES_DATABASE = "app"
_CREDENTIALS_FILE_MODE = 0o600


class ServiceFailedToStart(RuntimeError):
    """Raised when a backing service doesn't become healthy in time."""


def network_name(workbench_name: str) -> str:
    return workbench_name.removesuffix("-workbench") + "-net"


def service_container_name(workbench_name: str, service_name: str) -> str:
    return workbench_name.removesuffix("-workbench") + f"-{service_name}"


def load_or_create_credentials(credentials_path: Path, repo_root: Path) -> dict[str, str]:
    """Read the repo's service credentials, generating them on first use. Never inside the repo."""
    if credentials_path.resolve().is_relative_to(repo_root.resolve()):
        raise ValueError(f"service credentials must live outside the repo: {credentials_path}")
    if credentials_path.is_file():
        pairs = (line.split("=", 1) for line in credentials_path.read_text().splitlines() if "=" in line)
        return {key: value for key, value in pairs}
    credentials = {"POSTGRES_PASSWORD": secrets.token_urlsafe(24)}
    credentials_path.parent.mkdir(parents=True, exist_ok=True)
    credentials_path.write_text("".join(f"{key}={value}\n" for key, value in credentials.items()))
    credentials_path.chmod(_CREDENTIALS_FILE_MODE)
    return credentials


class ServiceManager:
    """Starts and stops one repo's backing services and the private network they share."""

    def __init__(self, docker: DockerClient, workbench_name: str, credentials: dict[str, str],
                 sleep: Callable[[float], None] = time.sleep):
        self._docker = docker
        self._workbench_name = workbench_name
        self._credentials = credentials
        self._sleep = sleep
        self.network = network_name(workbench_name)

    def ensure_network(self) -> str:
        if not self._docker.run(["network", "inspect", self.network], 30).succeeded:
            _require(self._docker.run(["network", "create", self.network], 30), "create network")
        return self.network

    def start(self, services: "tuple[Service, ...]") -> dict[str, str]:
        """Start each service (replacing leftovers from a crashed run) and wait until it's healthy.
        Returns the environment the workbench needs to reach them."""
        environment: dict[str, str] = {}
        for service in services:
            container = service_container_name(self._workbench_name, service.name)
            self._docker.run(["rm", "-f", container], 60)
            _require(self._docker.run(self._run_arguments(service, container), 300), f"start {service.name}")
            self._wait_until_healthy(service.name, container)
            environment.update(self._connection_environment(service.name, container))
        return environment

    def stop_all(self) -> None:
        for service_name in ("postgres", "redis"):
            self._docker.run(["rm", "-f", service_container_name(self._workbench_name, service_name)], 60)

    def remove_network(self) -> None:
        self._docker.run(["network", "rm", self.network], 30)

    def _run_arguments(self, service: "Service", container: str) -> list[str]:
        volume = f"{container}-data"
        if service.name == "postgres":
            major = int(service.version.split(".")[0])
            # Postgres 18 moved its data directory up one level; mounting the old path would leave
            # data in an anonymous volume that isn't kept.
            data_path = "/var/lib/postgresql" if major >= 18 else "/var/lib/postgresql/data"
            return ["run", "-d", "--name", container, "--network", self.network,
                    "-v", f"{volume}:{data_path}",
                    "-e", f"POSTGRES_USER={POSTGRES_USER}",
                    "-e", f"POSTGRES_PASSWORD={self._credentials['POSTGRES_PASSWORD']}",
                    "-e", f"POSTGRES_DB={POSTGRES_DATABASE}",
                    f"postgres:{service.version}"]
        if service.name == "redis":
            return ["run", "-d", "--name", container, "--network", self.network,
                    "-v", f"{volume}:/data", f"redis:{service.version}"]
        raise ValueError(f"unsupported service {service.name!r}")

    def _wait_until_healthy(self, service_name: str, container: str) -> None:
        check = (["exec", container, "pg_isready", "-U", POSTGRES_USER, "-d", POSTGRES_DATABASE]
                 if service_name == "postgres" else ["exec", container, "redis-cli", "ping"])
        deadline = time.monotonic() + SERVICE_STARTUP_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if self._docker.run(check, 10).succeeded:
                return
            self._sleep(1)
        raise ServiceFailedToStart(f"{service_name} ({container}) not healthy after {SERVICE_STARTUP_TIMEOUT_SECONDS}s")

    def _connection_environment(self, service_name: str, container: str) -> dict[str, str]:
        if service_name == "postgres":
            password = self._credentials["POSTGRES_PASSWORD"]
            return {"DATABASE_URL": f"postgresql://{POSTGRES_USER}:{password}@{container}:5432/{POSTGRES_DATABASE}"}
        return {"REDIS_URL": f"redis://{container}:6379/0"}


def _require(result: DockerResult, action: str) -> DockerResult:
    if not result.succeeded:
        raise WorkbenchUnavailable(f"docker could not {action}: {result.stderr.strip()[-1000:]}")
    return result


# --- docker workbench ---

OUTPUT_TAIL_CHARACTERS = 4000
QUIESCE_TIMEOUT_SECONDS = 10
_CONTAINER_GONE = ("No such container", "is not running")

# Kills every process except PID 1 (the init), the container's main process, and this shell.
# Processes are found through /proc so it works in any image, with or without `ps`.
_QUIESCE_SCRIPT = """
main="$1"
for entry in /proc/[0-9]*; do
  pid="${entry#/proc/}"
  [ "$pid" = 1 ] || [ "$pid" = "$main" ] || [ "$pid" = "$$" ] || kill -KILL "$pid" 2>/dev/null
done
sleep 0.2
for entry in /proc/[0-9]*; do
  pid="${entry#/proc/}"
  [ "$pid" = 1 ] || [ "$pid" = "$main" ] || [ "$pid" = "$$" ] || [ ! -r "$entry/cmdline" ] || [ -z "$(tr -d '\\0' < "$entry/cmdline" 2>/dev/null)" ] || { echo "survivor $pid"; exit 1; }
done
"""


class DockerWorkbench:
    """The workbench container for one repo, driven through the `docker` CLI."""

    def __init__(self, docker: DockerClient, repo_root: Path, reports_directory: Path, image: str,
                 network: str, environment: dict[str, str]):
        self._docker = docker
        self._repo_root = repo_root.resolve()
        reports = reports_directory.resolve()
        if reports.is_relative_to(self._repo_root):
            raise ValueError(f"reports directory must be outside the repo: {reports}")
        self._reports = reports
        self._image = image
        self._network = network
        self._environment = environment
        self._main_pid: str | None = None
        self.name = workbench_name_for(self._repo_root)

    def start(self) -> None:
        self._reports.mkdir(parents=True, exist_ok=True)
        prepare_protected_directories(self._repo_root)
        self._docker.run(["rm", "-f", self.name], 60)
        # Pinned here so the image can't change how the container runs: the main process, the
        # user, and no health check (Docker would re-run one after every quiesce).
        arguments = ["run", "-d", "--init", "--name", self.name, "--network", self._network, "-w", WORKBENCH_REPO_MOUNT,
                     "--user", "0:0", "--no-healthcheck", "--entrypoint", "sleep",
                     *workbench_mount_arguments(self._repo_root),
                     "--mount", f"type=bind,src={self._reports},dst={REPORTS_MOUNT}"]
        for key, value in sorted(self._environment.items()):
            arguments += ["-e", f"{key}={value}"]
        _require(self._docker.run([*arguments, self._image, "infinity"], 300), "start the workbench")
        self._main_pid = self._find_main_process()

    def _find_main_process(self) -> str:
        for _ in range(20):
            children = _require(self._docker.run(["exec", self.name, "cat", "/proc/1/task/1/children"], 30),
                                "inspect the workbench")
            if children.stdout.split():
                return children.stdout.split()[0]
            time.sleep(0.25)
        raise WorkbenchUnavailable(f"workbench {self.name} has no main process")

    def ensure_running(self) -> None:
        """Restart the workbench once if it's gone (it holds no state beyond the mounts)."""
        if self._is_running():
            return
        self.start()
        if not self._is_running():
            raise WorkbenchUnavailable(f"workbench {self.name} stopped and could not be restarted")

    def _is_running(self) -> bool:
        result = self._docker.run(["inspect", "-f", "{{.State.Running}}", self.name], 30)
        return result.succeeded and result.stdout.strip() == "true"

    def stop(self) -> None:
        self._docker.run(["rm", "-f", self.name], 60)

    def execute(self, command: str, environment: dict[str, str], timeout_seconds: int) -> CommandResult:
        arguments = ["exec", "-w", WORKBENCH_REPO_MOUNT]
        for key, value in sorted(environment.items()):
            arguments += ["-e", f"{key}={value}"]
        result = self._docker.run([*arguments, self.name, "sh", "-c", command], timeout_seconds)
        self._raise_if_gone(result)
        output = (result.stdout + result.stderr)[-OUTPUT_TAIL_CHARACTERS:]
        if result.timed_out:
            # Killing the docker client leaves the command running inside the container.
            self.quiesce()
            return CommandResult(124, output, True)
        return CommandResult(result.exit_code, output, False)

    def quiesce(self) -> None:
        if self._main_pid is None:
            raise WorkbenchUnavailable("workbench was not started")
        deadline = time.monotonic() + QUIESCE_TIMEOUT_SECONDS
        while True:
            result = self._docker.run(["exec", "-u", "0", self.name, "sh", "-c", _QUIESCE_SCRIPT, "quiesce", self._main_pid], 30)
            self._raise_if_gone(result)
            if result.succeeded:
                return
            if time.monotonic() > deadline:
                raise WorkbenchUnavailable(f"processes survived quiescing: {result.stdout.strip()}")
            time.sleep(0.5)

    def read_report(self, report_name: str) -> str | None:
        path = self._reports / report_name
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None

    def clear_report(self, report_name: str) -> None:
        (self._reports / report_name).unlink(missing_ok=True)

    def _raise_if_gone(self, result: DockerResult) -> None:
        """A command's own output can say "is not running" (e.g. a failing test about Redis), so
        Docker is asked directly before treating the workbench as gone."""
        if result.exit_code == 0 or not any(marker in result.stderr for marker in _CONTAINER_GONE):
            return
        if self._is_running():
            return
        raise WorkbenchUnavailable(f"workbench {self.name} is gone: {result.stderr.strip()[-500:]}")


# --- session (lifecycle Facade) ---

IMAGE_BUILD_TIMEOUT_SECONDS = 3600


class WorkbenchBuildFailed(RuntimeError):
    """Raised when the workbench image can't be built; the run stops before any agent starts."""


class WorkbenchSession:
    """Starts everything a run needs (image, network, services, workbench) and always tears it
    down, even when the run raises. Entering returns the running workbench."""

    def __init__(self, docker: DockerClient, plan: "Plan", repo_root: Path, control: "ControlDirectory"):
        self._docker = docker
        self._plan = plan
        self._repo_root = repo_root.resolve()
        self._control = control
        self._services: ServiceManager | None = None
        self._workbench: DockerWorkbench | None = None

    def __enter__(self) -> DockerWorkbench:
        try:
            image = self._ensure_image()
            name = workbench_name_for(self._repo_root)
            credentials = load_or_create_credentials(self._control.services_env_path, self._repo_root)
            self._services = ServiceManager(self._docker, name, credentials)
            network = self._services.ensure_network()
            environment = self._services.start(self._plan.services)
            self._workbench = DockerWorkbench(self._docker, self._repo_root, self._control.reports_directory,
                                              image, network, environment)
            self._workbench.start()
            return self._workbench
        except BaseException:
            self._tear_down()
            raise

    def __exit__(self, *exception) -> None:
        self._tear_down()

    def _ensure_image(self) -> str:
        recipe = image_recipe(self._repo_root)
        if self._docker.run(["image", "inspect", recipe.tag], 60).succeeded:
            return recipe.tag
        build = self._docker.run(["build", "-t", recipe.tag, "-"], IMAGE_BUILD_TIMEOUT_SECONDS, stdin=recipe.dockerfile)
        if not build.succeeded:
            raise WorkbenchBuildFailed(f"building the workbench image failed:\n{build.stderr[-3000:]}")
        return recipe.tag

    def _tear_down(self) -> None:
        steps = []
        if self._workbench is not None:
            steps.append(self._workbench.stop)
        if self._services is not None:
            steps += [self._services.stop_all, self._services.remove_network]
        for step in steps:
            try:
                step()
            except Exception as error:  # teardown must not mask the run's own exception
                print(f"aba: teardown step failed: {error}", file=sys.stderr)
