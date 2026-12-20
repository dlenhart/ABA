"""Stage 4, runtime: the workbench port and its Docker adapter, read-only mounts, the image recipe,
backing services, and the session that starts and tears all of it down."""

import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from aba.plan import WORKBENCH_DOCKERFILE, DescribedService, fill_placeholders
from aba.policy_gate import (
    ACCEPTANCE_TEST_DIRECTORY,
    InvalidPolicyInput,
    PROTECTED_PATHS,
    WORKBENCH_NAME_PATTERN,
)

if TYPE_CHECKING:  # repository.py imports this module, so the type is only named here
    from aba.plan import AnyService, Plan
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
        """Text of `<REPORTS_MOUNT>/<report_name>`, or None if absent. Raises `UnsafeReport` for
        anything but a regular file (a link could point at any file on the host)."""

    def clear_report(self, report_name: str) -> None:
        """Delete `<REPORTS_MOUNT>/<report_name>` if present."""

    def quiesce(self) -> None:
        """Stop every process an agent or a test left running, so nothing writes between checks."""

    def ensure_running(self) -> None:
        """Make sure the workbench is up, restarting it once if needed; raises `WorkbenchUnavailable`."""


class WorkbenchUnavailable(RuntimeError):
    """Raised when the workbench container is missing, stopped, or Docker can't be reached."""


# Far above any real JUnit or scanner report.
MAX_REPORT_BYTES = 64 * 2**20


def _require_report_name(report_name: str) -> None:
    if "/" in report_name or report_name in ("", ".", ".."):
        raise ValueError(f"not a report name: {report_name!r}")


class UnsafeReport(ValueError):
    """Raised for a report that isn't a regular file. The reports folder is writable from inside
    the workbench, and ABA reads it on the host: a link there could point at any file on the Mac,
    whose contents would then reach the agents in their feedback."""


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
# Docker's CLI says this two ways: a socket file with nothing listening, or no socket file at all
# (Docker Desktop quit).
_DAEMON_UNREACHABLE = re.compile(r"Cannot connect to the Docker daemon|failed to connect to the docker API")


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


def minimal_docker_environment() -> dict[str, str]:
    """Only what the docker CLI needs. Compose interpolation (`${VAR}`) then can't hand the user's
    shell secrets to agent-written compose files; the repo's own `.env` still applies."""
    return {name: os.environ[name] for name in _PASSED_THROUGH if name in os.environ}


class CliDockerClient:
    """`environment=None` means `minimal_docker_environment()`."""

    def __init__(self, environment: dict[str, str] | None = None):
        self._environment = environment

    def run(self, arguments: list[str], timeout_seconds: int, stdin: str | None = None) -> DockerResult:
        environment = self._environment if self._environment is not None else minimal_docker_environment()
        try:
            completed = subprocess.run(
                ["docker", *arguments], input=stdin, capture_output=True, text=True,
                timeout=timeout_seconds, env=environment, check=False,
            )
        except subprocess.TimeoutExpired as error:
            return DockerResult(124, _text(error.stdout), _text(error.stderr), timed_out=True)
        if completed.returncode != 0 and _DAEMON_UNREACHABLE.search(completed.stderr):
            raise DockerUnavailable(completed.stderr.strip())
        return DockerResult(completed.returncode, completed.stdout, completed.stderr, timed_out=False)


def _text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    return value.decode(errors="replace") if isinstance(value, bytes) else value


# --- image recipe ---
PLAYWRIGHT_VERSION = "1.66.0"
BASE_IMAGE = f"mcr.microsoft.com/playwright:v{PLAYWRIGHT_VERSION}-noble"
# Inside the package, so a non-editable install (`uv tool install`) carries it.
WORKBENCH_DIRECTORY = Path(__file__).parent / "workbench"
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


def build_base_image(docker: DockerClient) -> str:
    """Build ABA's base workbench image ahead of a first run (an app's own additions build on top of
    it from Docker's cache). Returns its tag; does nothing when it is already there."""
    with tempfile.TemporaryDirectory() as no_app:
        recipe = image_recipe(Path(no_app))
    _build_image_unless_present(docker, recipe)
    return recipe.tag


def _build_image_unless_present(docker: DockerClient, recipe: ImageRecipe) -> None:
    if docker.run(["image", "inspect", recipe.tag], 60).succeeded:
        return
    build = docker.run(["build", "-t", recipe.tag, "-"], IMAGE_BUILD_TIMEOUT_SECONDS, stdin=recipe.dockerfile)
    if not build.succeeded:
        raise WorkbenchBuildFailed(f"building the workbench image failed:\n{build.stderr[-3000:]}")


# --- backing services ---
# Each service the plan names runs as its own container on a private network that only ABA's
# containers join. They publish no ports to the host. Data lives in named volumes so it survives
# between runs. One Strategy per kind of service says how to run it; `ServiceManager` does the rest.

SERVICE_STARTUP_TIMEOUT_SECONDS = 60
# Some databases (Cassandra, Oracle) need minutes for their first start, and their images are large.
DESCRIBED_SERVICE_STARTUP_TIMEOUT_SECONDS = 180
IMAGE_PULL_TIMEOUT_SECONDS = 1800
DESCRIBED_SERVICE_MEMORY = "4g"
DESCRIBED_SERVICE_PIDS_LIMIT = 4096
# Asks from another container whether a port answers, for images with no client or shell of their own.
PORT_CHECK_IMAGE = "busybox:1.37"
SERVICE_LABEL = "aba.workbench"
SERVICE_STOP_SECONDS = 10
_LOG_TAIL_CHARACTERS = 2000
# The superuser: ABA uses it only to set up the app's role; its password never leaves the
# credentials file. The app (and so the agents) connect as APP_ROLE, which has no superuser rights
# (a superuser can run programs in the service container with `COPY ... TO PROGRAM`).
POSTGRES_USER = "aba"
POSTGRES_DATABASE = "app"
APP_ROLE = "app"
_CREDENTIALS_FILE_MODE = 0o600
_GENERATED_CREDENTIALS = ("POSTGRES_PASSWORD", "POSTGRES_APP_PASSWORD")
# What `secrets.token_urlsafe` makes; checked before a password goes into SQL text.
_PASSWORD_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,}$")
# No process in an ABA container may gain privileges through a setuid program.
NO_NEW_PRIVILEGES = ("--security-opt", "no-new-privileges")


class ServiceFailedToStart(RuntimeError):
    """Raised when a backing service doesn't become healthy in time."""


def network_name(workbench_name: str) -> str:
    return workbench_name.removesuffix("-workbench") + "-net"


def service_container_name(workbench_name: str, service_name: str) -> str:
    return workbench_name.removesuffix("-workbench") + f"-{service_name}"


def _password_key(service: "DescribedService") -> str:
    return f"{service.name}.password"


def _admin_password_key(service: "DescribedService") -> str:
    return f"{service.name}.admin_password"


def generate_credentials(services: "Sequence[AnyService]" = ()) -> dict[str, str]:
    credentials = {key: secrets.token_urlsafe(24) for key in _GENERATED_CREDENTIALS}
    for service in services:
        if isinstance(service, DescribedService):
            for key in (_password_key(service), _admin_password_key(service)):
                # Letters and digits only, so it is safe in any URL, command, or configuration; the
                # prefix satisfies databases that insist on upper case, lower case, and a digit.
                credentials[key] = "Aa1" + secrets.token_hex(16)
    return credentials


def load_or_create_credentials(credentials_path: Path, repo_root: Path,
                               services: "Sequence[AnyService]" = ()) -> dict[str, str]:
    """Read the repo's service credentials, generating what `services` need and the file lacks.
    Never inside the repo."""
    if credentials_path.resolve().is_relative_to(repo_root.resolve()):
        raise ValueError(f"service credentials must live outside the repo: {credentials_path}")
    if credentials_path.is_symlink():
        raise ValueError(f"service credentials must be a regular file, not a link: {credentials_path}")
    credentials: dict[str, str] = {}
    if credentials_path.is_file():
        pairs = (line.split("=", 1) for line in credentials_path.read_text().splitlines() if "=" in line)
        credentials = {key: value for key, value in pairs}
    missing = {key: value for key, value in generate_credentials(services).items() if key not in credentials}
    credentials = {**credentials, **missing}
    if missing or not credentials_path.is_file() or stat.S_IMODE(credentials_path.stat().st_mode) != _CREDENTIALS_FILE_MODE:
        _write_private_file(credentials_path, "".join(f"{key}={value}\n" for key, value in credentials.items()))
    return credentials


def _write_private_file(path: Path, text: str) -> None:
    """Write `text` to `path` with mode 0600 from the first byte, replacing it atomically: a reader
    never sees a half-written file, and no one else can ever read it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")  # created 0600
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as temporary_file:
            temporary_file.write(text)
        os.replace(temporary_name, path)
    except BaseException:
        Path(temporary_name).unlink(missing_ok=True)
        raise


class ServiceStrategy(Protocol):
    """How to run one kind of service."""

    name: str
    startup_timeout_seconds: int
    helper_images: tuple[str, ...]  # what `is_ready` runs besides the service

    def image(self) -> str: ...

    def options(self, volume_prefix: str) -> list[str]:
        """Arguments for `docker run`, before the image. `volume_prefix` goes before the data folder:
        `<volume>:`, or nothing for data that goes away with the container."""

    def command(self) -> list[str]:
        """Arguments for the image itself."""

    def is_ready(self, docker: DockerClient, container: str, network: str) -> bool: ...

    def set_up(self, docker: DockerClient, container: str) -> None:
        """Runs once the service is ready, on every start."""

    def connection(self, container: str) -> dict[str, str]:
        """The variables the app reads to reach the service."""


class PostgresStrategy:
    name = "postgres"
    helper_images = ()
    startup_timeout_seconds = SERVICE_STARTUP_TIMEOUT_SECONDS

    def __init__(self, version: str, credentials: dict[str, str]):
        self._version = version
        self._credentials = credentials

    def image(self) -> str:
        return f"postgres:{self._version}"

    def options(self, volume_prefix: str) -> list[str]:
        major = int(re.match(r"\d+", self._version).group())
        # Postgres 18 moved its data directory up one level; mounting the old path would leave
        # data in an anonymous volume that isn't kept.
        data_path = "/var/lib/postgresql" if major >= 18 else "/var/lib/postgresql/data"
        return ["-v", f"{volume_prefix}{data_path}",
                "-e", f"POSTGRES_USER={POSTGRES_USER}",
                "-e", f"POSTGRES_PASSWORD={self._credentials['POSTGRES_PASSWORD']}",
                "-e", f"POSTGRES_DB={POSTGRES_DATABASE}"]

    def command(self) -> list[str]:
        return []

    def is_ready(self, docker: DockerClient, container: str, network: str) -> bool:
        # Over TCP: on first start, Postgres's setup runs a temporary server that only answers on its
        # local socket, before the database exists.
        return docker.run(["exec", container, "pg_isready", "-h", "127.0.0.1", "-U", POSTGRES_USER,
                           "-d", POSTGRES_DATABASE], 10).succeeded

    def set_up(self, docker: DockerClient, container: str) -> None:
        """Create (or update) the app's role and give it the database. Safe to repeat: the password
        is set every time, so it follows the credentials file."""
        password = self._credentials["POSTGRES_APP_PASSWORD"]
        if not _PASSWORD_PATTERN.fullmatch(password):
            raise ValueError("the Postgres app password in the credentials file has unexpected characters")
        statements = (
            f"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{APP_ROLE}') "
            f"THEN CREATE ROLE {APP_ROLE}; END IF; END $$;",
            f"ALTER ROLE {APP_ROLE} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '{password}';",
            f"ALTER DATABASE {POSTGRES_DATABASE} OWNER TO {APP_ROLE};",
            f"ALTER SCHEMA public OWNER TO {APP_ROLE};",
        )
        # As the superuser, with no password: the official image trusts connections from inside its
        # own container (`host all all 127.0.0.1/32 trust`). The SQL goes in on stdin, so the app's
        # password never appears in a process list.
        command = ["exec", "-i", container, "psql", "-h", "127.0.0.1", "-U", POSTGRES_USER, "-d", POSTGRES_DATABASE,
                   "-v", "ON_ERROR_STOP=1", "-q", "-f", "-"]
        result = docker.run(command, 60, stdin="\n".join(statements) + "\n")
        if not result.succeeded:
            raise ServiceFailedToStart(f"postgres ({container}): setting up the app role failed: "
                                       f"{result.stderr.strip()[-500:]}")

    def connection(self, container: str) -> dict[str, str]:
        password = self._credentials["POSTGRES_APP_PASSWORD"]
        return {"DATABASE_URL": f"postgresql://{APP_ROLE}:{password}@{container}:5432/{POSTGRES_DATABASE}"}


class RedisStrategy:
    name = "redis"
    helper_images = ()
    startup_timeout_seconds = SERVICE_STARTUP_TIMEOUT_SECONDS

    def __init__(self, version: str):
        self._version = version

    def image(self) -> str:
        return f"redis:{self._version}"

    def options(self, volume_prefix: str) -> list[str]:
        return ["-v", f"{volume_prefix}/data"]

    def command(self) -> list[str]:
        return []

    def is_ready(self, docker: DockerClient, container: str, network: str) -> bool:
        return docker.run(["exec", container, "redis-cli", "ping"], 10).succeeded

    def set_up(self, docker: DockerClient, container: str) -> None:
        return None

    def connection(self, container: str) -> dict[str, str]:
        return {"REDIS_URL": f"redis://{container}:6379/0"}


class DescribedServiceStrategy:
    """A service the plan describes. Its host name is a short network alias: the container's name can
    be longer than the 63 characters a host name may have. `aba-` keeps it apart from the app's own compose
    services, whose network the workbench joins in the final pass."""

    startup_timeout_seconds = DESCRIBED_SERVICE_STARTUP_TIMEOUT_SECONDS
    helper_images = (PORT_CHECK_IMAGE,)

    def __init__(self, service: "DescribedService", credentials: dict[str, str]):
        self.name = service.name
        self._service = service
        self._host = f"aba-{service.name}"
        self._values = {
            "password": credentials[_password_key(service)],
            "admin_password": credentials[_admin_password_key(service)],
            "host": self._host,
            "port": str(service.port),
        }

    def image(self) -> str:
        return self._service.image

    def options(self, volume_prefix: str) -> list[str]:
        options = ["--network-alias", self._host, "--pids-limit", str(DESCRIBED_SERVICE_PIDS_LIMIT),
                   "--memory", DESCRIBED_SERVICE_MEMORY]
        if self._service.data is not None:
            options += ["-v", f"{volume_prefix}{self._service.data}"]
        for key, value in self._service.environment.items():
            options += ["-e", f"{key}={self._fill(value)}"]
        return options

    def command(self) -> list[str]:
        return [self._fill(argument) for argument in self._service.command]

    def is_ready(self, docker: DockerClient, container: str, network: str) -> bool:
        """The plan's own check, if any, and then the port, as the app will reach it: that also catches
        a wrong `port`."""
        health = [self._fill(argument) for argument in self._service.health]
        if health and not docker.run(["exec", container, *health], 15).succeeded:
            return False
        return docker.run(["run", "--rm", "--network", network, *NO_NEW_PRIVILEGES, PORT_CHECK_IMAGE,
                           "nc", "-z", "-w", "3", self._host, str(self._service.port)], 60).succeeded

    def set_up(self, docker: DockerClient, container: str) -> None:
        return None

    def connection(self, container: str) -> dict[str, str]:
        return {variable: self._fill(value) for variable, value in self._service.connection.items()}

    def _fill(self, text: str) -> str:
        return fill_placeholders(text, self._values)


def service_strategy(service: "AnyService", credentials: dict[str, str]) -> ServiceStrategy:
    if isinstance(service, DescribedService):
        return DescribedServiceStrategy(service, credentials)
    if service.name == "postgres":
        return PostgresStrategy(service.version, credentials)
    if service.name == "redis":
        return RedisStrategy(service.version)
    raise ValueError(f"unsupported service {service.name!r}")


class ServiceManager:
    """Starts and stops one repo's backing services and the private network they share."""

    def __init__(self, docker: DockerClient, workbench_name: str, credentials: dict[str, str],
                 sleep: Callable[[float], None] = time.sleep, is_data_kept: bool = True):
        self._docker = docker
        self._is_data_kept = is_data_kept
        self._started: tuple[ServiceStrategy, ...] = ()
        self._workbench_name = workbench_name
        self._credentials = credentials
        self._sleep = sleep
        self.network = network_name(workbench_name)

    def ensure_network(self) -> str:
        if not self._docker.run(["network", "inspect", self.network], 30).succeeded:
            _require(self._docker.run(["network", "create", self.network], 30), "create network")
        return self.network

    def start(self, services: "Sequence[AnyService]") -> dict[str, str]:
        """Start each service (replacing leftovers from a crashed run, whatever its plan named) and
        wait until it's ready. Returns the environment the workbench needs to reach them."""
        self.stop_all()
        environment: dict[str, str] = {}
        for service in services:
            strategy = service_strategy(service, self._credentials)
            self._start_one(strategy)
            self._started += (strategy,)
            environment.update(strategy.connection(self._container(strategy)))
        return environment

    def ensure_running(self) -> None:
        """Replace a service that stopped during the build (out of memory, say), so its failure isn't
        taken for the app's. Its data is in its volume."""
        for strategy in self._started:
            running = self._docker.run(["inspect", "-f", "{{.State.Running}}", self._container(strategy)], 30)
            if running.succeeded and running.stdout.strip() == "true":
                continue
            try:
                self._start_one(strategy)
            except ServiceFailedToStart as error:
                raise WorkbenchUnavailable(f"a service stopped and could not be restarted: {error}") from error

    def _container(self, strategy: ServiceStrategy) -> str:
        return service_container_name(self._workbench_name, strategy.name)

    def _start_one(self, strategy: ServiceStrategy) -> None:
        container = self._container(strategy)
        self._docker.run(["rm", "-f", container], 60)
        for image in (strategy.image(), *strategy.helper_images):
            self._pull_unless_present(image, strategy.name)
        is_first_start = self._is_data_kept and not self._docker.run(
            ["volume", "inspect", self._volume(container)], 30).succeeded
        try:
            started = self._docker.run(self._run_arguments(strategy, container), 300)
            if not started.succeeded:
                raise ServiceFailedToStart(f"docker could not start {strategy.name} ({strategy.image()}): "
                                           f"{self._without_passwords(started.stderr).strip()[-1000:]}")
            self._wait_until_ready(strategy, container)
            strategy.set_up(self._docker, container)
        except BaseException:
            if is_first_start:
                # Half-initialized data would be taken for a finished database on every later start.
                self._docker.run(["rm", "-f", "-v", container], 60)
                self._docker.run(["volume", "rm", "-f", self._volume(container)], 60)
            raise

    def stop_all(self) -> None:
        """By label, so a service the current plan no longer names is stopped too."""
        listed = self._docker.run(["ps", "-aq", "--filter", f"label={SERVICE_LABEL}={self._workbench_name}"], 30)
        containers = listed.stdout.split()
        if containers:
            # Stopped before removal, so a database that saves now and then can write what it holds.
            self._docker.run(["stop", "-t", str(SERVICE_STOP_SECONDS), *containers], 60)
            # -v: an image may declare more data folders than the plan keeps. Named volumes stay.
            self._docker.run(["rm", "-f", "-v", *containers], 60)

    def remove_network(self) -> None:
        self._docker.run(["network", "rm", self.network], 30)

    @staticmethod
    def _volume(container: str) -> str:
        return f"{container}-data"

    def _run_arguments(self, strategy: ServiceStrategy, container: str) -> list[str]:
        return ["run", "-d", "--name", container, "--network", self.network,
                "--label", f"{SERVICE_LABEL}={self._workbench_name}", *NO_NEW_PRIVILEGES,
                *strategy.options(f"{self._volume(container)}:" if self._is_data_kept else ""), strategy.image(), *strategy.command()]

    def _pull_unless_present(self, image: str, service_name: str) -> None:
        if self._docker.run(["image", "inspect", image], 60).succeeded:
            return
        pulled = self._docker.run(["pull", "-q", image], IMAGE_PULL_TIMEOUT_SECONDS)
        if not pulled.succeeded:
            raise ServiceFailedToStart(f"docker could not download {image} for {service_name}: "
                                       f"{pulled.stderr.strip()[-1000:]}")

    def _wait_until_ready(self, strategy: ServiceStrategy, container: str) -> None:
        deadline = time.monotonic() + strategy.startup_timeout_seconds
        while time.monotonic() < deadline:
            if strategy.is_ready(self._docker, container, self.network):
                return
            running = self._docker.run(["inspect", "-f", "{{.State.Running}}", container], 30)
            if running.succeeded and running.stdout.strip() == "false":
                raise ServiceFailedToStart(self._describe_failure(strategy, container, "stopped by itself"))
            self._sleep(1)
        raise ServiceFailedToStart(self._describe_failure(
            strategy, container, f"was not healthy after {strategy.startup_timeout_seconds}s"))

    def _describe_failure(self, strategy: ServiceStrategy, container: str, problem: str) -> str:
        logs = self._docker.run(["logs", "--tail", "30", container], 30)
        text = self._without_passwords(logs.stdout + logs.stderr).strip()[-_LOG_TAIL_CHARACTERS:] or "(nothing)"
        data = (" If it can't use the data an earlier run left, remove that (this deletes it) with "
                f"`docker volume rm {self._volume(container)}`." if self._is_data_kept else "")
        return f"{strategy.name} ({strategy.image()}) {problem}.{data} Its last output:\n{text}"

    def _without_passwords(self, text: str) -> str:
        for password in self._credentials.values():
            text = text.replace(password, "[redacted]")
        return text


def try_services(docker: DockerClient, repo_root: Path, services: "Sequence[AnyService]") -> None:
    """Start the plan's services for real, with names, passwords, and data of their own, and remove
    everything again. Its data goes in unnamed volumes, which Docker removes with the containers. Raises `ServiceFailedToStart` when one doesn't work. It never touches a build's
    services, so it is safe while one runs."""
    trial_name = workbench_name_for(repo_root).removesuffix("-workbench") + "-trial-workbench"
    manager = ServiceManager(docker, trial_name, generate_credentials(services), is_data_kept=False)
    try:
        manager.ensure_network()
        manager.start(services)  # first removes what a trial that was cut off left
    except WorkbenchUnavailable as error:
        raise ServiceFailedToStart(str(error)) from error
    finally:
        manager.stop_all()
        manager.remove_network()


def _require(result: DockerResult, action: str) -> DockerResult:
    if not result.succeeded:
        raise WorkbenchUnavailable(f"docker could not {action}: {result.stderr.strip()[-1000:]}")
    return result


# --- docker workbench ---

OUTPUT_TAIL_CHARACTERS = 4000
# Bounds on what agent-run commands can consume: a fork bomb or a runaway build stops here
# instead of taking Docker Desktop's VM down with it.
WORKBENCH_PIDS_LIMIT = 4096
WORKBENCH_MEMORY = "8g"
# The workbench runs as root (builds install packages and own files), so its power is cut down by
# capability instead: every capability is dropped, and only these, which builds as root need, are
# given back. An allowlist, so a capability a future Docker adds to its defaults doesn't reach agents.
# Left out of Docker's defaults: NET_RAW (raw sockets, spoofing), MKNOD, SYS_CHROOT, SETPCAP,
# SETFCAP, AUDIT_WRITE.
WORKBENCH_CAPABILITIES: tuple[str, ...] = (
    "CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID",  # installing packages, owning and moving files
    "KILL",                                        # quiescing: stopping what agents and tests left running
    "SETGID", "SETUID",                            # tools that drop to another user (apt's _apt)
    "NET_BIND_SERVICE",                            # an app listening on a port below 1024
)

QUIESCE_TIMEOUT_SECONDS = 10
_CONTAINER_GONE = ("No such container", "is not running")

# Kills every process except PID 1 (the init), the container's main process, and this shell.
# Processes are found through /proc so it works in any image, with or without `ps`. A killed process
# can stay listed as a zombie (Z) until its parent collects it; anything else alive is a survivor.
_QUIESCE_SCRIPT = """
main="$1"
for entry in /proc/[0-9]*; do
  pid="${entry#/proc/}"
  [ "$pid" = 1 ] || [ "$pid" = "$main" ] || [ "$pid" = "$$" ] || kill -KILL "$pid" 2>/dev/null
done
sleep 0.2
for entry in /proc/[0-9]*; do
  pid="${entry#/proc/}"
  [ "$pid" = 1 ] || [ "$pid" = "$main" ] || [ "$pid" = "$$" ] && continue
  state="$(sed 's/.*) //' "$entry/stat" 2>/dev/null | cut -c1)"
  case "$state" in ""|Z|X) ;; *) echo "survivor $pid"; exit 1;; esac
done
"""


class DockerWorkbench:
    """The workbench container for one repo, driven through the `docker` CLI."""

    def __init__(self, docker: DockerClient, repo_root: Path, reports_directory: Path, image: str,
                 network: str, environment: dict[str, str], ensure_services: Callable[[], None] = lambda: None):
        self._docker = docker
        self._ensure_services = ensure_services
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
                     "--pids-limit", str(WORKBENCH_PIDS_LIMIT), "--memory", WORKBENCH_MEMORY,
                     *NO_NEW_PRIVILEGES, "--cap-drop", "ALL",
                     *(argument for capability in WORKBENCH_CAPABILITIES for argument in ("--cap-add", capability)),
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
        """Restart the workbench once if it's gone (it holds no state beyond the mounts), and any
        backing service that stopped."""
        self._ensure_services()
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
        _require_report_name(report_name)
        try:
            # O_NOFOLLOW: a link is refused, not followed. O_NONBLOCK: a named pipe can't hang the read.
            descriptor = os.open(self._reports / report_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError as error:
            # Whatever a test left there (a link, a socket, an unreadable file) fails the gate; it
            # must never crash the run.
            reason = "is a link" if error.errno == errno.ELOOP else f"can't be read ({error.strerror})"
            raise UnsafeReport(f"the report at {report_name} {reason} (refused)") from error
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            os.close(descriptor)
            raise UnsafeReport(f"the report at {report_name} isn't a regular file (refused)")
        with os.fdopen(descriptor, "rb") as report:
            # The read happens on the host: a sparse 64 GB file costs a test nothing to make.
            if status.st_size > MAX_REPORT_BYTES:
                raise UnsafeReport(f"the report at {report_name} is larger than {MAX_REPORT_BYTES // 2**20} MiB (refused)")
            data = report.read(MAX_REPORT_BYTES + 1)
            if len(data) > MAX_REPORT_BYTES:
                raise UnsafeReport(f"the report at {report_name} is larger than {MAX_REPORT_BYTES // 2**20} MiB (refused)")
            return data.decode("utf-8", errors="replace")

    def clear_report(self, report_name: str) -> None:
        """Remove whatever is at the report's name, so the next test run starts clean. A folder a
        test left there is removed too (`rmtree` doesn't follow links)."""
        _require_report_name(report_name)
        path = self._reports / report_name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
            return
        path.unlink(missing_ok=True)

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
            credentials = load_or_create_credentials(self._control.services_env_path, self._repo_root,
                                                     self._plan.services)
            self._services = ServiceManager(self._docker, name, credentials)
            network = self._services.ensure_network()
            environment = self._services.start(self._plan.services)
            self._workbench = DockerWorkbench(self._docker, self._repo_root, self._control.reports_directory,
                                              image, network, environment, self._services.ensure_running)
            self._workbench.start()
            return self._workbench
        except BaseException:
            self._tear_down()
            raise

    def __exit__(self, *exception) -> None:
        self._tear_down()

    def _ensure_image(self) -> str:
        recipe = image_recipe(self._repo_root)
        _build_image_unless_present(self._docker, recipe)
        self._remove_previous_image(recipe.tag)
        return recipe.tag

    def _remove_previous_image(self, current_tag: str) -> None:
        """Images are ~4 GB; drop the one this repo used before. Best effort: another repo with
        the same recipe may still use it (Docker then refuses), and a removed image only costs a
        rebuild. Other repos' images are never touched."""
        record = self._control.workbench_image_record_path
        previous = record.read_text(encoding="utf-8").strip() if record.is_file() else ""
        if previous and previous != current_tag:
            self._docker.run(["image", "rm", previous], 120)
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(current_tag + "\n", encoding="utf-8")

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


def remove_leftover_workbench(docker: DockerClient, repo_root: Path) -> None:
    """Remove the workbench a crashed run or closed session left running, if any. With Docker
    unreachable nothing can be running, so that is not an error."""
    try:
        docker.run(["rm", "-f", workbench_name_for(repo_root)], 60)
    except DockerUnavailable:
        return


# --- compose stack ---
# The app's own `docker-compose.yml`, run on the host's Docker by ABA (never by an agent). It is
# validated (`aba.verify.check_compose_config`) on the resolved model before anything runs.

COMPOSE_FILE = "docker-compose.yml"
MINIMUM_COMPOSE_VERSION = (2, 24)  # `!reset`, used to strip host ports in the final pass


def require_compose_version(docker: DockerClient) -> str:
    """The Compose version, refusing one older than ABA needs."""
    result = docker.run(["compose", "version", "--short"], 30)
    match = re.match(r"v?(\d+)\.(\d+)", result.stdout.strip())
    if not result.succeeded or match is None:
        raise ComposeUnavailable(f"docker compose is not available: {result.stderr.strip()[-500:]}")
    if (int(match.group(1)), int(match.group(2))) < MINIMUM_COMPOSE_VERSION:
        raise ComposeUnavailable(f"docker compose {result.stdout.strip()} is older than "
                                 f"{'.'.join(map(str, MINIMUM_COMPOSE_VERSION))}")
    return result.stdout.strip()


class ComposeInvalid(RuntimeError):
    """Raised when `docker compose config` can't resolve the app's compose file (the coder's to fix)."""


class ComposeUnavailable(RuntimeError):
    """Raised when Docker Compose is missing or too old (the user's to fix, not the coder's)."""


def final_project_name(repo_root: Path) -> str:
    return f"aba-{repo_identity(repo_root)}-final"


def default_project_name(repo_root: Path) -> str:
    """The project name plain `docker compose up` derives from the folder; `aba start` passes it
    explicitly so a `name:` in the file can't point it at another project's containers."""
    name = re.sub(r"[^a-z0-9_-]", "", repo_root.resolve().name.lower()).lstrip("_-")
    if not name:
        raise ComposeInvalid(f"can't derive a compose project name from {repo_root.name!r}")
    return name


class ComposeStack:
    """One compose project for the repo's `docker-compose.yml`.

    `project_name=None` lets compose name it from the folder, so `aba start` and a plain
    `docker compose up` share one stack; the final pass uses its own project so it never touches
    the user's. The same client (and so the same environment) resolves and runs the file, so
    `${VAR}` interpolation can't differ between what was validated and what runs.
    """

    def __init__(self, docker: DockerClient, repo_root: Path, project_name: str | None, override_path: Path | None):
        self._docker = docker
        self._repo_root = repo_root.resolve()
        self._project_name = project_name
        self._override_path = override_path
        self._connected: list[tuple[str, str]] = []

    @property
    def compose_file(self) -> Path:
        return self._repo_root / COMPOSE_FILE

    def require_compose(self) -> None:
        require_compose_version(self._docker)

    def resolved_config(self) -> dict:
        """The fully resolved model (includes, extends, interpolation, absolute paths), with env
        files left as paths so they can be checked."""
        self._require_regular_host_files()
        result = self._docker.run([*self._base(with_override=False), "config", "--format", "json",
                                   "--no-env-resolution"], 120)
        if not result.succeeded:
            raise ComposeInvalid(f"docker compose config failed: {result.stderr.strip()[-2000:]}")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise ComposeInvalid(f"docker compose config printed no JSON: {error}") from error

    def write_ports_reset_override(self, service_names: list[str]) -> None:
        """Publish nothing on the host: the final pass reaches the app over Docker's network, and
        an unattended run shouldn't expose agent-written code to the user's network."""
        if self._override_path is None:
            raise ValueError("this stack has no override file")
        lines = ["services:"] + [f"  {json.dumps(name)}:\n    ports: !reset []" for name in service_names]
        self._override_path.parent.mkdir(parents=True, exist_ok=True)
        self._override_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def up(self, timeout_seconds: int) -> DockerResult:
        self._require_regular_host_files()
        return self._docker.run([*self._base(), "up", "--build", "-d", "--wait", "--wait-timeout",
                                 str(timeout_seconds)], timeout_seconds + 600)

    def build(self, timeout_seconds: int) -> DockerResult:
        self._require_regular_host_files()
        return self._docker.run([*self._base(), "build"], timeout_seconds)

    def _require_regular_host_files(self) -> None:
        """Compose reads the compose file and the repo's `.env` on the host, following links: an
        agent could point them at any file on the Mac (credentials, keys) and have its values
        interpolated into the app or echoed in an error. Both must be plain files in the repo.
        (Teardown skips this check, so a broken stack can always be removed.)"""
        for name in (COMPOSE_FILE, ".env"):
            path = self._repo_root / name
            if path.is_symlink():
                raise ComposeInvalid(f"{name} is a link; ABA reads it on the host, so it must be a regular file")
            if path.exists() and not path.is_file():
                raise ComposeInvalid(f"{name} isn't a regular file")

    def connect(self, workbench_name: str, service: str) -> str:
        """Attach the workbench to every network the service's container is on, and return the
        container's IP address. Browsers must use the address, not the service name: Chromium forces
        HTTPS for some bare names, `web` and `app` among them."""
        container = self._docker.run([*self._base(), "ps", "-q", service], 60)
        container_id = container.stdout.strip().splitlines()[0] if container.stdout.strip() else ""
        if not container.succeeded or not container_id:
            raise WorkbenchUnavailable(f"service {service} has no running container")
        inspected = _require(self._docker.run(["inspect", "-f", "{{json .NetworkSettings.Networks}}", container_id], 30),
                             f"inspect {service}")
        networks = json.loads(inspected.stdout or "{}")
        for network in sorted(networks):
            _require(self._docker.run(["network", "connect", network, workbench_name], 30), f"connect to {network}")
            self._connected.append((network, workbench_name))
        addresses = [networks[network].get("IPAddress") for network in sorted(networks)]
        address = next(filter(None, addresses), None)
        if address is None:
            raise WorkbenchUnavailable(f"service {service} has no IP address on its networks")
        return address

    def down(self) -> None:
        """Disconnect the workbench and remove the stack and its volumes. Never raises."""
        steps = [["network", "disconnect", "-f", network, workbench] for network, workbench in self._connected]
        steps.append([*self._base(), "down", "-v", "--remove-orphans"])
        for arguments in steps:
            try:
                self._docker.run(arguments, 300)
            except Exception as error:  # teardown must not mask what happened before it
                print(f"aba: compose teardown step failed: {error}", file=sys.stderr)
        self._connected = []
        if self._project_name is not None:
            self._remove_by_project_label()

    def _remove_by_project_label(self) -> None:
        """`compose down` needs a compose file it can parse; a crashed run may have left a stack
        whose file is now broken or gone, so anything labeled with the project goes too."""
        label = f"label=com.docker.compose.project={self._project_name}"
        listings = (
            (["ps", "-aq", "--filter", label], ["rm", "-f"]),
            (["network", "ls", "-q", "--filter", label], ["network", "rm"]),
            (["volume", "ls", "-q", "--filter", label], ["volume", "rm", "-f"]),
        )
        for listing, removal in listings:
            try:
                found = self._docker.run(listing, 60).stdout.split()
                if found:
                    self._docker.run([*removal, *found], 120)
            except Exception as error:
                print(f"aba: compose cleanup step failed: {error}", file=sys.stderr)

    def _base(self, with_override: bool = True) -> list[str]:
        arguments = ["compose", "-f", str(self.compose_file)]
        if with_override and self._override_path is not None and self._override_path.is_file():
            arguments += ["-f", str(self._override_path)]
        if self._project_name is not None:
            arguments += ["-p", self._project_name]
        return arguments
