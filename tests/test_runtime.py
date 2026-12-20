import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from aba.policy_gate import InvalidPolicyInput
from aba.runtime import (
    BASE_IMAGE,
    CliDockerClient,
    DockerUnavailable,
    PLAYWRIGHT_VERSION,
    READ_ONLY_IN_WORKBENCH,
    WorkbenchDockerfileInvalid,
    image_recipe,
    prepare_protected_directories,
    workbench_mount_arguments,
    workbench_name_for,
)


# --- docker client ---

@pytest.mark.parametrize("message", [
    "Cannot connect to the Docker daemon at unix:///x. Is the docker daemon running?",
    "failed to connect to the docker API at unix:///Users/x/.docker/run/docker.sock; check if the path is correct "
    "and if the daemon is running: dial unix /Users/x/.docker/run/docker.sock: connect: no such file or directory",
])
def test_unreachable_daemon_raises(monkeypatch, message):
    def fake_run(*arguments, **keywords):
        return subprocess.CompletedProcess(arguments, 1, "", message)
    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(DockerUnavailable):
        CliDockerClient().run(["ps"], 5)


def test_timeout_returns_timed_out(monkeypatch):
    def fake_run(*arguments, **keywords):
        raise subprocess.TimeoutExpired(arguments, 5, output=b"partial")
    monkeypatch.setattr(subprocess, "run", fake_run)
    result = CliDockerClient().run(["exec", "x", "sleep", "9"], 5)
    assert result.timed_out and result.stdout == "partial" and not result.succeeded


def test_environment_is_minimal(monkeypatch):
    seen = {}

    def fake_run(*arguments, **keywords):
        seen.update(keywords["env"])
        return subprocess.CompletedProcess(arguments, 0, "", "")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    CliDockerClient().run(["ps"], 5)
    assert "GITHUB_TOKEN" not in seen and "PATH" in seen


# --- image recipe ---


def test_recipe_starts_from_pinned_base(tmp_path):
    recipe = image_recipe(tmp_path)
    assert f"FROM {BASE_IMAGE}" in recipe.dockerfile
    assert f"ABA_PLAYWRIGHT_VERSION={PLAYWRIGHT_VERSION}" in recipe.dockerfile


def test_app_dockerfile_is_appended_after_base(tmp_path):
    (tmp_path / "aba").mkdir()
    (tmp_path / "aba" / "workbench.Dockerfile").write_text("RUN apt-get install -y openjdk-21-jdk\n")
    dockerfile = image_recipe(tmp_path).dockerfile
    assert dockerfile.index(f"FROM {BASE_IMAGE}") < dockerfile.index("openjdk-21-jdk")


@pytest.mark.parametrize("text", ["FROM ubuntu:24.04\nRUN x\n", "RUN x\n  from alpine AS other\n"])
def test_app_dockerfile_with_from_is_rejected(tmp_path, text):
    (tmp_path / "aba").mkdir()
    (tmp_path / "aba" / "workbench.Dockerfile").write_text(text)
    with pytest.raises(WorkbenchDockerfileInvalid):
        image_recipe(tmp_path)


def test_tag_is_content_hash(tmp_path):
    (tmp_path / "aba").mkdir()
    dockerfile = tmp_path / "aba" / "workbench.Dockerfile"
    dockerfile.write_text("RUN echo one\n")
    first = image_recipe(tmp_path).tag
    assert first == image_recipe(tmp_path).tag and first.startswith("aba-workbench:")
    dockerfile.write_text("RUN echo two\n")
    assert image_recipe(tmp_path).tag != first


# --- workbench ---

def test_workbench_name_for_path_with_spaces(tmp_path):
    repo = tmp_path / "App Builder (ABA)"
    repo.mkdir()
    assert re.fullmatch(r"aba-app-builder-aba-[0-9a-f]{8}-workbench", workbench_name_for(repo))


def test_same_folder_name_in_two_places_gets_two_names(tmp_path):
    first, second = tmp_path / "a" / "app", tmp_path / "b" / "app"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    assert workbench_name_for(first) != workbench_name_for(second)


def test_long_names_are_trimmed(tmp_path):
    repo = tmp_path / ("very-long-name-" * 10)
    repo.mkdir()
    name = workbench_name_for(repo)
    assert len(name) <= len("aba--workbench") + 40 + 9


def test_unusable_name_raises():
    with pytest.raises(ValueError):
        workbench_name_for(Path("/x/!!!"))


# --- workbench mounts ---

def make_repo(parent: Path, name: str = "repo") -> Path:
    repo = parent / name
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo.resolve()


def mount_specs(arguments: list[str]) -> list[str]:
    assert arguments[0::2] == ["--mount"] * (len(arguments) // 2)
    return arguments[1::2]


def test_repo_is_mounted_read_write_first(tmp_path):
    repo = make_repo(tmp_path)
    prepare_protected_directories(repo)
    first = mount_specs(workbench_mount_arguments(repo))[0]
    assert first == f"type=bind,src={repo},dst=/workspace"


def test_every_protected_path_is_mounted_read_only(tmp_path):
    repo = make_repo(tmp_path)
    prepare_protected_directories(repo)
    (repo / "CLAUDE.md").write_text("# rules\n")
    specs = mount_specs(workbench_mount_arguments(repo))[1:]
    expected = [
        f"type=bind,src={repo / relative},dst=/workspace/{relative},readonly"
        for relative in READ_ONLY_IN_WORKBENCH
    ]
    assert specs == expected
    assert {".git", ".claude", "aba", "tests/acceptance", "CLAUDE.md"} <= set(READ_ONLY_IN_WORKBENCH)


def test_missing_claude_md_is_skipped_not_created(tmp_path):
    repo = make_repo(tmp_path)
    prepare_protected_directories(repo)
    specs = mount_specs(workbench_mount_arguments(repo))
    assert not any("CLAUDE.md" in spec for spec in specs)
    assert not (repo / "CLAUDE.md").exists()


def test_prepare_creates_missing_protected_directories(tmp_path):
    repo = make_repo(tmp_path)
    prepare_protected_directories(repo)
    for relative in (".claude", "aba", "docs/architecture", "docs/product", "tests/acceptance"):
        assert (repo / relative).is_dir()


def test_unprepared_directory_fails_fast(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(InvalidPolicyInput):
        workbench_mount_arguments(repo)


def test_rejects_repo_without_git(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(InvalidPolicyInput):
        workbench_mount_arguments(plain)


def test_rejects_comma_in_repo_path(tmp_path):
    repo = make_repo(tmp_path, "a,b")
    with pytest.raises(InvalidPolicyInput):
        prepare_protected_directories(repo)


def test_path_with_spaces_and_parentheses(tmp_path):
    repo = make_repo(tmp_path, "App Builder (ABA)")
    prepare_protected_directories(repo)
    assert mount_specs(workbench_mount_arguments(repo))[0].startswith(f"type=bind,src={repo},")


# --- backing services ---

from aba.plan import Service  # noqa: E402
from aba.runtime import (  # noqa: E402
    DockerResult,
    DockerWorkbench,
    ServiceFailedToStart,
    ServiceManager,
    WorkbenchSession,
    WorkbenchUnavailable,
    load_or_create_credentials,
)
from tests.fakes import FakeDocker  # noqa: E402

CREDENTIALS = {"POSTGRES_PASSWORD": "pw", "POSTGRES_APP_PASSWORD": "app-password-0123456789"}
FAILED = DockerResult(1, "", "boom", False)


def started_services(*services, docker=None):
    docker = docker or FakeDocker()
    manager = ServiceManager(docker, "aba-recipes-workbench", CREDENTIALS, sleep=lambda seconds: None)
    return docker, manager.start(services)


def test_postgres_run_arguments():
    docker, _ = started_services(Service(name="postgres", version="16"))
    assert docker.commands("run") == [[
        "run", "-d", "--name", "aba-recipes-postgres", "--network", "aba-recipes-net",
        "--label", "aba.workbench=aba-recipes-workbench", "--security-opt", "no-new-privileges",
        "-v", "aba-recipes-postgres-data:/var/lib/postgresql/data",
        "-e", "POSTGRES_USER=aba", "-e", "POSTGRES_PASSWORD=pw", "-e", "POSTGRES_DB=app", "postgres:16"]]
    assert not any("-p" in call for call in docker.calls)


def test_postgres_18_uses_new_data_directory():
    docker, _ = started_services(Service(name="postgres", version="18"))
    assert "aba-recipes-postgres-data:/var/lib/postgresql" in docker.commands("run")[0]


def test_redis_run_arguments():
    docker, _ = started_services(Service(name="redis", version="7"))
    assert docker.commands("run")[0] == ["run", "-d", "--name", "aba-recipes-redis", "--network", "aba-recipes-net",
                                         "--label", "aba.workbench=aba-recipes-workbench", "--security-opt", "no-new-privileges",
                                         "-v", "aba-recipes-redis-data:/data", "redis:7"]


def test_environment_urls():
    _, environment = started_services(Service(name="postgres", version="16"), Service(name="redis", version="7"))
    assert environment == {"DATABASE_URL": "postgresql://app:app-password-0123456789@aba-recipes-postgres:5432/app",
                           "REDIS_URL": "redis://aba-recipes-redis:6379/0"}


def test_leftover_container_is_replaced():
    docker, _ = started_services(Service(name="redis", version="7"))
    removal, start = docker.calls.index(["rm", "-f", "aba-recipes-redis"]), docker.calls.index(docker.commands("run")[0])
    assert removal < start


def test_health_timeout_raises(monkeypatch):
    from aba.runtime import PostgresStrategy

    monkeypatch.setattr(PostgresStrategy, "startup_timeout_seconds", 0.05)
    docker = FakeDocker(responses={"exec aba-recipes-postgres": [FAILED] * 1_000_000})
    with pytest.raises(ServiceFailedToStart):
        started_services(Service(name="postgres", version="16"), docker=docker)


def test_credentials_file_mode_600_and_reused(tmp_path):
    path = tmp_path / "control" / "services.env"
    first = load_or_create_credentials(path, tmp_path / "repo")
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert load_or_create_credentials(path, tmp_path / "repo") == first
    assert len(first["POSTGRES_PASSWORD"]) >= 24 and len(first["POSTGRES_APP_PASSWORD"]) >= 24


def test_credentials_file_is_created_private(tmp_path, monkeypatch):
    opened = []
    real_open = os.open
    monkeypatch.setattr(os, "open", lambda path, flags, mode=0o777: opened.append((flags, mode)) or real_open(path, flags, mode))
    load_or_create_credentials(tmp_path / "control" / "services.env", tmp_path / "repo")
    assert [mode for _, mode in opened] == [0o600]  # private from the moment it exists


def test_credentials_gain_the_app_password_and_keep_existing_keys(tmp_path):
    path = tmp_path / "services.env"
    path.write_text("POSTGRES_PASSWORD=old-superuser-password\n")
    path.chmod(0o644)
    credentials = load_or_create_credentials(path, tmp_path / "repo")
    assert credentials["POSTGRES_PASSWORD"] == "old-superuser-password"
    assert path.read_text().startswith("POSTGRES_PASSWORD=old-superuser-password\nPOSTGRES_APP_PASSWORD=")
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_postgres_app_role_is_set_up_after_health_and_has_no_superuser():
    docker, _ = started_services(Service(name="postgres", version="16"))
    health = docker.commands("exec aba-recipes-postgres pg_isready")
    assert health and health[0][3:5] == ["-h", "127.0.0.1"]
    [role_setup] = docker.commands("exec -i aba-recipes-postgres psql")
    assert docker.calls.index(role_setup) > docker.calls.index(health[-1])
    sql = docker.stdins[docker.calls.index(role_setup)]
    assert "app-password" not in " ".join(role_setup)  # the password goes in on stdin, not in the process list
    assert "IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app')" in sql
    assert "ALTER ROLE app WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD 'app-password-0123456789'" in sql
    assert "ALTER DATABASE app OWNER TO app" in sql and "ALTER SCHEMA public OWNER TO app" in sql
    assert "ON_ERROR_STOP=1" in role_setup and role_setup[-2:] == ["-f", "-"]


def test_postgres_app_role_failure_and_bad_password_are_refused():
    from aba.runtime import ServiceFailedToStart

    failing = FakeDocker(responses={"exec -i aba-recipes-postgres psql": [DockerResult(1, "", "permission denied", False)]})
    with pytest.raises(ServiceFailedToStart, match="permission denied"):
        started_services(Service(name="postgres", version="16"), docker=failing)
    manager = ServiceManager(FakeDocker(), "aba-recipes-workbench", {**CREDENTIALS, "POSTGRES_APP_PASSWORD": "x'; DROP"},
                             sleep=lambda seconds: None)
    with pytest.raises(ValueError, match="unexpected characters"):
        manager.start((Service(name="postgres", version="16"),))


def test_credentials_never_inside_repo(tmp_path):
    with pytest.raises(ValueError):
        load_or_create_credentials(tmp_path / "repo" / "services.env", tmp_path / "repo")


# --- described services ---

from aba.plan import DescribedService  # noqa: E402
from aba.runtime import generate_credentials, try_services  # noqa: E402

MYSQL = DescribedService(
    name="mysql", image="mysql:8.4", port=3306, data="/var/lib/mysql", command=("--verbose",),
    environment={"MYSQL_PASSWORD": "{password}", "MYSQL_ROOT_PASSWORD": "{admin_password}"},
    health=("mysqladmin", "ping", "-p{password}"), connection={"DATABASE_URL": "mysql://app:{password}@{host}:{port}/app"},
)
MYSQL_CREDENTIALS = {**CREDENTIALS, "mysql.password": "Aa1secret", "mysql.admin_password": "Aa1admin"}


def mysql_manager(docker):
    return ServiceManager(docker, "aba-recipes-workbench", MYSQL_CREDENTIALS, sleep=lambda seconds: None)


def test_described_service_runs_as_the_plan_says():
    docker = FakeDocker()
    environment = mysql_manager(docker).start((MYSQL,))
    assert environment == {"DATABASE_URL": "mysql://app:Aa1secret@aba-mysql:3306/app"}
    run = docker.commands("run -d")[0]
    assert run == ["run", "-d", "--name", "aba-recipes-mysql", "--network", "aba-recipes-net",
                   "--label", "aba.workbench=aba-recipes-workbench", "--security-opt", "no-new-privileges",
                   "--network-alias", "aba-mysql", "--pids-limit", "4096", "--memory", "4g",
                   "-v", "aba-recipes-mysql-data:/var/lib/mysql",
                   "-e", "MYSQL_PASSWORD=Aa1secret", "-e", "MYSQL_ROOT_PASSWORD=Aa1admin", "mysql:8.4", "--verbose"]
    assert docker.commands("exec aba-recipes-mysql mysqladmin ping -pAa1secret")
    [port_check] = docker.commands("run --rm")
    assert port_check[-2:] == ["aba-mysql", "3306"]


def test_described_service_waits_for_its_port_even_when_healthy():
    docker = FakeDocker(responses={"run --rm": [FAILED, FAILED]})
    mysql_manager(docker).start((MYSQL,))
    assert len(docker.commands("run --rm")) == 3


def test_service_without_health_or_data_only_checks_the_port():
    docker = FakeDocker()
    mysql_manager(docker).start((MYSQL.model_copy(update={"health": (), "data": None}),))
    assert not docker.commands("exec") and "-v" not in docker.commands("run -d")[0]


def test_service_that_stops_fails_at_once_with_its_output_and_no_password():
    docker = FakeDocker(responses={
        "exec": [FAILED], "inspect -f": [DockerResult(0, "false\n", "", False)],
        "logs": [DockerResult(0, "", "bad option, password was Aa1secret", False)]})
    with pytest.raises(ServiceFailedToStart) as failure:
        mysql_manager(docker).start((MYSQL,))
    message = str(failure.value)
    assert "stopped by itself" in message and "bad option" in message and "aba-recipes-mysql-data" in message
    assert "Aa1secret" not in message


def test_image_that_cannot_be_downloaded_is_reported():
    docker = FakeDocker(responses={"image inspect": [FAILED], "pull": [DockerResult(1, "", "manifest unknown", False)]})
    with pytest.raises(ServiceFailedToStart, match="manifest unknown"):
        mysql_manager(docker).start((MYSQL,))
    assert not docker.commands("run")


def test_services_of_an_earlier_plan_are_stopped_by_label():
    docker = FakeDocker(responses={"ps -aq": [DockerResult(0, "abc\ndef\n", "", False)]})
    mysql_manager(docker).start(())
    assert docker.calls == [["ps", "-aq", "--filter", "label=aba.workbench=aba-recipes-workbench"],
                            ["stop", "-t", "10", "abc", "def"], ["rm", "-f", "-v", "abc", "def"]]


@pytest.mark.parametrize("is_volume_new", [True, False])
def test_failed_first_start_leaves_no_half_made_data(is_volume_new):
    responses = {"exec": [FAILED], "inspect -f": [DockerResult(0, "false\n", "", False)]}
    if is_volume_new:
        responses["volume inspect"] = [FAILED]
    docker = FakeDocker(responses=responses)
    with pytest.raises(ServiceFailedToStart, match="docker volume rm aba-recipes-mysql-data"):
        mysql_manager(docker).start((MYSQL,))
    assert bool(docker.commands("volume rm")) is is_volume_new  # an earlier run's data is never deleted


def test_service_that_stopped_is_started_again():
    docker = FakeDocker()
    manager = mysql_manager(docker)
    manager.start((MYSQL,))
    manager.ensure_running()
    assert len(docker.commands("run -d")) == 1
    docker.responses["inspect -f"] = [DockerResult(0, "false\n", "", False)]
    manager.ensure_running()
    assert len(docker.commands("run -d")) == 2 and not docker.commands("volume rm")
    docker.responses.update({"inspect -f": [FAILED], "run -d": [FAILED]})
    with pytest.raises(WorkbenchUnavailable, match="could not be restarted"):
        manager.ensure_running()


def test_credentials_cover_described_services_and_stay_the_same(tmp_path):
    path = tmp_path / "control" / "services.env"
    before = load_or_create_credentials(path, tmp_path / "repo")
    with_mysql = load_or_create_credentials(path, tmp_path / "repo", (MYSQL,))
    assert with_mysql.items() > before.items()
    assert with_mysql["mysql.password"] != with_mysql["mysql.admin_password"] and with_mysql["mysql.password"].isalnum()
    assert load_or_create_credentials(path, tmp_path / "repo") == with_mysql  # kept for redaction


@pytest.mark.parametrize("is_working", [True, False])
def test_trial_uses_its_own_names_and_removes_everything(tmp_path, is_working):
    repo = make_repo(tmp_path, "app")
    docker = FakeDocker(responses={} if is_working else {"run -d": [FAILED]})
    if is_working:
        try_services(docker, repo, (MYSQL,))
    else:
        with pytest.raises(ServiceFailedToStart):
            try_services(docker, repo, (MYSQL,))
    trial = workbench_name_for(repo).removesuffix("-workbench") + "-trial"
    assert docker.commands("run -d")[0][3] == f"{trial}-mysql"
    run = docker.commands("run -d")[0]
    assert run[run.index("-v") + 1] == "/var/lib/mysql"  # unnamed, so it goes with the container
    assert docker.calls[-1] == ["network", "rm", f"{trial}-net"]


# --- docker workbench ---


def make_repo_with_git(path):
    path.mkdir(parents=True)
    (path / ".git").mkdir()
    return path.resolve()


def started_workbench(tmp_path, docker=None):
    docker = docker or FakeDocker()
    repo = make_repo_with_git(tmp_path / "repo")
    workbench = DockerWorkbench(docker, repo, tmp_path / "control" / "reports", "aba-workbench:abc",
                                "aba-test-net", {"DATABASE_URL": "postgresql://x"})
    workbench.start()
    return docker, workbench, repo


def test_start_arguments(tmp_path):
    docker, workbench, repo = started_workbench(tmp_path)
    run = docker.commands("run")[0]
    assert run[:8] == ["run", "-d", "--init", "--name", workbench.name, "--network", "aba-test-net", "-w"]
    for spec in workbench_mount_arguments(repo)[1::2]:
        assert spec in run
    assert f"type=bind,src={(tmp_path / 'control' / 'reports').resolve()},dst=/aba-reports" in run
    assert "DATABASE_URL=postgresql://x" in run
    assert run[-2:] == ["aba-workbench:abc", "infinity"]
    for pinned in (["--entrypoint", "sleep"], ["--user", "0:0"]):
        assert run[run.index(pinned[0]) + 1] == pinned[1]
    assert "--no-healthcheck" in run
    assert not any("docker.sock" in part for part in run)
    assert run[run.index("--pids-limit") + 1] == "4096"
    assert run[run.index("--memory") + 1] == "8g"


def test_workbench_runs_with_reduced_privileges(tmp_path):
    docker, _, _ = started_workbench(tmp_path)
    run = docker.commands("run")[0]
    assert run[run.index("--security-opt") + 1] == "no-new-privileges"
    assert run[run.index("--cap-drop") + 1] == "ALL"
    added = {run[index + 1] for index, part in enumerate(run) if part == "--cap-add"}
    assert added == {"CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "SETGID", "SETUID", "NET_BIND_SERVICE"}
    assert "NET_RAW" not in added


def test_execute_arguments(tmp_path):
    docker, workbench, _ = started_workbench(tmp_path)
    workbench.execute("npm test", {"ABA_REPORT_PATH": "/aba-reports/unit.xml"}, 60)
    assert docker.calls[-1] == ["exec", "-w", "/workspace", "-e", "ABA_REPORT_PATH=/aba-reports/unit.xml",
                                workbench.name, "sh", "-c", "npm test"]


def test_timeout_quiesces(tmp_path):
    docker, workbench, _ = started_workbench(tmp_path)
    docker.responses["exec -w"] = [DockerResult(124, "partial", "", True)]
    result = workbench.execute("sleep 999", {}, 1)
    assert result.timed_out and result.exit_code == 124
    quiesce = docker.calls[-1]
    assert quiesce[:3] == ["exec", "-u", "0"] and quiesce[3] == workbench.name and quiesce[-1] == "7"


def test_not_running_raises_unavailable(tmp_path):
    docker, workbench, _ = started_workbench(tmp_path)
    docker.responses["exec -w"] = [DockerResult(1, "", "Error response from daemon: container abc is not running", False)]
    docker.responses["inspect -f"] = [DockerResult(0, "false\n", "", False)]
    with pytest.raises(WorkbenchUnavailable):
        workbench.execute("ls", {}, 10)


def test_command_output_mentioning_not_running_is_not_a_dead_workbench(tmp_path):
    docker, workbench, _ = started_workbench(tmp_path)
    docker.responses["exec -w"] = [DockerResult(1, "", "Error: redis server is not running", False)]
    result = workbench.execute("npm test", {}, 10)
    assert result.exit_code == 1 and "redis server is not running" in result.output_tail


def test_ensure_running_restarts_once(tmp_path):
    docker, workbench, _ = started_workbench(tmp_path)
    docker.responses["inspect -f"] = [DockerResult(0, "false\n", "", False), DockerResult(0, "true\n", "", False)]
    workbench.ensure_running()
    assert len(docker.commands("run -d")) == 2


def test_ensure_running_raises_when_restart_fails(tmp_path):
    docker, workbench, _ = started_workbench(tmp_path)
    docker.responses["inspect -f"] = [DockerResult(0, "false\n", "", False)] * 2
    with pytest.raises(WorkbenchUnavailable):
        workbench.ensure_running()


@pytest.mark.parametrize("text", [
    "FR\\\nOM alpine:latest\n",
    "ENTRYPOINT [\"sh\"]\n",
    "CMD sleep 1\n",
    "USER nobody\n",
    "HEALTHCHECK CMD true\n",
    "VOLUME /data\n",
    "ONBUILD RUN x\n",
    "SHELL [\"bash\", \"-c\"]\n",
    "COPY src /src\n",
    "ENV PLAYWRIGHT_BROWSERS_PATH=/elsewhere\n",
    "ENV NODE_OPTIONS=--require /x.js\n",
    "ENV ABA_REPORT_PATH /tmp/x\n",
])
def test_app_dockerfile_refuses_runtime_changes(tmp_path, text):
    (tmp_path / "aba").mkdir()
    (tmp_path / "aba" / "workbench.Dockerfile").write_text(text)
    with pytest.raises(WorkbenchDockerfileInvalid):
        image_recipe(tmp_path)


def test_app_dockerfile_allows_installs(tmp_path):
    (tmp_path / "aba").mkdir()
    (tmp_path / "aba" / "workbench.Dockerfile").write_text(
        "# tools\nCOPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/\nENV UV_LINK_MODE=copy\n"
        "RUN apt-get update \\\n  && apt-get install -y openjdk-21-jdk\nWORKDIR /workspace\n")
    assert "openjdk-21-jdk" in image_recipe(tmp_path).dockerfile


def test_quiesce_before_start_raises(tmp_path):
    repo = make_repo_with_git(tmp_path / "repo")
    workbench = DockerWorkbench(FakeDocker(), repo, tmp_path / "reports", "img", "net", {})
    with pytest.raises(WorkbenchUnavailable):
        workbench.quiesce()


def test_reports_read_from_host(tmp_path):
    _, workbench, _ = started_workbench(tmp_path)
    (tmp_path / "control" / "reports" / "unit.xml").write_text("<testsuites/>")
    assert workbench.read_report("unit.xml") == "<testsuites/>"
    workbench.clear_report("unit.xml")
    assert workbench.read_report("unit.xml") is None


def test_reports_directory_inside_repo_raises(tmp_path):
    repo = make_repo_with_git(tmp_path / "repo")
    with pytest.raises(ValueError):
        DockerWorkbench(FakeDocker(), repo, repo / "reports", "img", "net", {})


# --- session ---


def session_parts(tmp_path, responses=None):
    from aba.plan import load_plan
    from aba.repository import ControlDirectory
    from tests.helpers import copy_valid_plan_repo

    repo = copy_valid_plan_repo(tmp_path / "repo")
    docker = FakeDocker(responses=dict(responses or {}))
    control = ControlDirectory(tmp_path / "control", repo)
    return docker, WorkbenchSession(docker, load_plan(repo), repo, control)


def test_enter_order(tmp_path):
    docker, session = session_parts(tmp_path, {"image inspect": [FAILED]})
    with session:
        pass
    verbs = [" ".join(call[:2]) for call in docker.calls]
    order = [verbs.index(v) for v in ("image inspect", "build -t", "network inspect", "rm -f")]
    assert order == sorted(order)
    assert verbs.index("build -t") < [i for i, call in enumerate(docker.calls) if call[:2] == ["run", "-d"] and "--init" in call][0]


def test_existing_image_not_rebuilt(tmp_path):
    docker, session = session_parts(tmp_path)
    with session:
        pass
    assert not docker.commands("build")


def test_teardown_runs_when_body_raises(tmp_path):
    docker, session = session_parts(tmp_path)
    with pytest.raises(RuntimeError, match="run failed"):
        with session:
            raise RuntimeError("run failed")
    name = workbench_name_for(tmp_path / "repo")
    assert ["rm", "-f", name] == docker.calls[-3] and docker.calls[-2][0] == "ps"  # then its services, by label
    assert docker.calls[-1] == ["network", "rm", name.removesuffix("-workbench") + "-net"]


def test_teardown_error_does_not_mask_original(tmp_path, capsys):
    docker, session = session_parts(tmp_path)

    def exploding_run(arguments, timeout_seconds, stdin=None):
        if arguments[:1] == ["network"] and arguments[1:2] == ["rm"]:
            raise OSError("docker vanished")
        return FakeDocker.run(docker, arguments, timeout_seconds, stdin)

    docker.run = exploding_run
    with pytest.raises(RuntimeError, match="original"):
        with session:
            raise RuntimeError("original")
    assert "teardown step failed" in capsys.readouterr().err


def test_build_failure_stops_before_services(tmp_path):
    from aba.runtime import WorkbenchBuildFailed

    docker, session = session_parts(tmp_path, {"image inspect": [FAILED], "build": [DockerResult(1, "", "bad RUN", False)]})
    with pytest.raises(WorkbenchBuildFailed, match="bad RUN"):
        with session:
            pass
    assert not [call for call in docker.calls if call[:2] == ["run", "-d"]]


def test_previous_image_removed_when_tag_changes(tmp_path):
    docker, session = session_parts(tmp_path)
    record = tmp_path / "control" / "workbench-image"
    record.parent.mkdir(parents=True)
    record.write_text("aba-workbench:old000000000\n")
    with session:
        pass
    assert docker.commands("image rm") == [["image", "rm", "aba-workbench:old000000000"]]
    assert record.read_text().strip().startswith("aba-workbench:") and "old" not in record.read_text()


def test_same_tag_is_not_removed(tmp_path):
    docker, session = session_parts(tmp_path)
    with session:
        pass
    with session:
        pass
    assert docker.commands("image rm") == []


def test_image_removal_failure_is_ignored(tmp_path):
    docker, session = session_parts(tmp_path, {"image rm": [FAILED]})
    record = tmp_path / "control" / "workbench-image"
    record.parent.mkdir(parents=True)
    record.write_text("aba-workbench:old000000000\n")
    with session:
        pass
    assert docker.commands("image rm")


# --- compose stack (Plan 4) ---


def compose_stack(tmp_path, responses=None, override=True):
    from aba.runtime import ComposeStack

    repo = tmp_path / "app"
    repo.mkdir(exist_ok=True)
    docker = FakeDocker(responses=dict(responses or {}))
    override_path = tmp_path / "control" / "compose-final.override.yml" if override else None
    return docker, ComposeStack(docker, repo, "aba-app-12345678-final", override_path), repo.resolve()


def test_stack_arguments(tmp_path):
    docker, stack, repo = compose_stack(tmp_path, {"compose -f": [DockerResult(0, '{"services": {}}', "", False)]})
    stack.resolved_config()
    assert docker.calls[0] == ["compose", "-f", str(repo / "docker-compose.yml"), "-p", "aba-app-12345678-final",
                               "config", "--format", "json", "--no-env-resolution"]
    stack.write_ports_reset_override(["web", "db"])
    override = (tmp_path / "control" / "compose-final.override.yml").read_text()
    assert '"web":\n    ports: !reset []' in override and '"db":' in override
    stack.up(300)
    up = docker.calls[-1]
    assert up[up.index("-f", 2) + 1].endswith("compose-final.override.yml")
    assert up[-6:] == ["up", "--build", "-d", "--wait", "--wait-timeout", "300"]


def test_config_failure_is_compose_invalid(tmp_path):
    from aba.runtime import ComposeInvalid

    docker, stack, _ = compose_stack(tmp_path, {"compose -f": [DockerResult(1, "", "yaml: bad indent", False)]})
    with pytest.raises(ComposeInvalid, match="bad indent"):
        stack.resolved_config()


def test_old_compose_is_unavailable(tmp_path):
    from aba.runtime import ComposeUnavailable

    docker, stack, _ = compose_stack(tmp_path, {"compose version": [DockerResult(0, "2.20.1\n", "", False)]})
    with pytest.raises(ComposeUnavailable, match="older"):
        stack.require_compose()


def test_connect_and_down_disconnects(tmp_path):
    docker, stack, _ = compose_stack(tmp_path, {
        "compose -f": [DockerResult(0, "abc123\n", "", False)],
        "inspect -f {{json .NetworkSettings.Networks}}": [DockerResult(
            0, '{"proj_default": {"IPAddress": "172.20.0.3"}, "proj_back": {"IPAddress": ""}}', "", False)],
    })
    assert stack.connect("aba-app-workbench", "web") == "172.20.0.3"
    assert docker.commands("network connect") == [
        ["network", "connect", "proj_back", "aba-app-workbench"], ["network", "connect", "proj_default", "aba-app-workbench"]]
    stack.down()
    assert docker.commands("network disconnect") == [
        ["network", "disconnect", "-f", "proj_back", "aba-app-workbench"],
        ["network", "disconnect", "-f", "proj_default", "aba-app-workbench"]]
    assert any(call[-3:] == ["down", "-v", "--remove-orphans"] for call in docker.calls)
    label = "label=com.docker.compose.project=aba-app-12345678-final"
    assert ["ps", "-aq", "--filter", label] in docker.calls and ["volume", "ls", "-q", "--filter", label] in docker.calls


def test_connect_without_an_address_is_unavailable(tmp_path):
    docker, stack, _ = compose_stack(tmp_path, {
        "compose -f": [DockerResult(0, "abc123\n", "", False)],
        "inspect -f {{json .NetworkSettings.Networks}}": [DockerResult(0, '{"proj_default": {}}', "", False)],
    })
    with pytest.raises(WorkbenchUnavailable, match="no IP address"):
        stack.connect("aba-app-workbench", "web")


def test_leftover_stack_removed_by_label(tmp_path):
    docker, stack, _ = compose_stack(tmp_path, {"ps -aq": [DockerResult(0, "c1\nc2\n", "", False)]})
    stack.down()
    assert ["rm", "-f", "c1", "c2"] in docker.calls


def test_down_never_raises(tmp_path):
    from aba.runtime import DockerUnavailable

    docker, stack, _ = compose_stack(tmp_path)

    def broken(arguments, timeout_seconds, stdin=None):
        raise DockerUnavailable("Cannot connect to the Docker daemon")

    docker.run = broken
    stack.down()  # prints, doesn't raise


# --- readiness (aba doctor) ---


def test_require_compose_version_returns_or_refuses():
    from aba.runtime import ComposeUnavailable, require_compose_version

    assert require_compose_version(FakeDocker(responses={"compose version": [DockerResult(0, "v2.24.0\n", "", False)]})) == "v2.24.0"
    with pytest.raises(ComposeUnavailable, match="older than 2.24"):
        require_compose_version(FakeDocker(responses={"compose version": [DockerResult(0, "2.23.9\n", "", False)]}))
    with pytest.raises(ComposeUnavailable, match="not available"):
        require_compose_version(FakeDocker(responses={"compose version": [DockerResult(1, "", "unknown command", False)]}))


def test_build_base_image_builds_once_and_only_the_base():
    from aba.runtime import build_base_image, image_recipe

    absent = DockerResult(1, "", "No such image", False)
    docker = FakeDocker(responses={"image inspect": [absent]})
    tag = build_base_image(docker)
    with tempfile.TemporaryDirectory() as empty:
        assert tag == image_recipe(Path(empty)).tag
    assert len(docker.commands("build")) == 1
    assert "# --- aba/workbench.Dockerfile ---" not in docker.stdins[-1]  # base only, no app additions

    present = FakeDocker()
    assert build_base_image(present) == tag and present.commands("build") == []


def test_build_base_image_failure_is_reported():
    from aba.runtime import WorkbenchBuildFailed, build_base_image

    docker = FakeDocker(responses={"image inspect": [DockerResult(1, "", "", False)],
                                   "build": [DockerResult(1, "", "network down", False)]})
    with pytest.raises(WorkbenchBuildFailed, match="network down"):
        build_base_image(docker)


# --- reading reports safely ---


def test_read_report_reads_a_regular_file_and_misses_cleanly(tmp_path):
    _, workbench, _ = started_workbench(tmp_path)
    (tmp_path / "control/reports/unit.xml").write_text("<testsuite/>")
    assert workbench.read_report("unit.xml") == "<testsuite/>"
    assert workbench.read_report("absent.xml") is None


@pytest.mark.parametrize("target", ["outside", "inside"])
def test_read_report_refuses_links(tmp_path, target):
    from aba.runtime import UnsafeReport

    _, workbench, _ = started_workbench(tmp_path)
    reports = tmp_path / "control/reports"
    secret = tmp_path / "id_rsa" if target == "outside" else reports / "real.xml"
    secret.write_text("PRIVATE KEY")
    (reports / "unit.xml").symlink_to(secret)
    with pytest.raises(UnsafeReport, match="is a link"):
        workbench.read_report("unit.xml")


def test_read_report_refuses_a_named_pipe_without_hanging(tmp_path):
    from aba.runtime import UnsafeReport

    _, workbench, _ = started_workbench(tmp_path)
    os.mkfifo(tmp_path / "control/reports/unit.xml")
    with pytest.raises(UnsafeReport, match="isn't a regular file"):
        workbench.read_report("unit.xml")


def test_read_report_takes_names_not_paths(tmp_path):
    _, workbench, _ = started_workbench(tmp_path)
    with pytest.raises(ValueError):
        workbench.read_report("../services.env")


def test_read_report_refuses_what_it_cannot_read_safely(tmp_path):
    import socket

    from aba.runtime import UnsafeReport

    _, workbench, _ = started_workbench(tmp_path)
    reports = tmp_path / "control/reports"
    locked = reports / "locked.xml"
    locked.write_text("<testsuite/>")
    locked.chmod(0o000)
    with pytest.raises(UnsafeReport, match="can't be read"):
        workbench.read_report("locked.xml")
    (reports / "folder.xml").mkdir()
    with pytest.raises(UnsafeReport):
        workbench.read_report("folder.xml")
    listener = socket.socket(socket.AF_UNIX)
    here = os.getcwd()
    try:
        os.chdir(reports)  # a socket's path must be short, so bind it by its name
        listener.bind("sock.xml")
        with pytest.raises(UnsafeReport):
            workbench.read_report("sock.xml")
    finally:
        os.chdir(here)
        listener.close()


def test_read_report_refuses_a_huge_report(tmp_path, monkeypatch):
    import aba.runtime as runtime

    monkeypatch.setattr(runtime, "MAX_REPORT_BYTES", 10)
    _, workbench, _ = started_workbench(tmp_path)
    (tmp_path / "control/reports/unit.xml").write_text("x" * 11)
    with pytest.raises(runtime.UnsafeReport, match="larger than"):
        workbench.read_report("unit.xml")


def test_clear_report_removes_a_folder_left_in_its_place(tmp_path):
    _, workbench, _ = started_workbench(tmp_path)
    left = tmp_path / "control/reports/unit.xml"
    (left / "nested").mkdir(parents=True)
    workbench.clear_report("unit.xml")
    assert not left.exists()


def test_credentials_link_is_refused_and_loose_mode_is_tightened(tmp_path):
    real = tmp_path / "elsewhere.env"
    real.write_text("POSTGRES_PASSWORD=a\nPOSTGRES_APP_PASSWORD=b\n")
    link = tmp_path / "control" / "services.env"
    link.parent.mkdir()
    link.symlink_to(real)
    with pytest.raises(ValueError, match="not a link"):
        load_or_create_credentials(link, tmp_path / "repo")
    loose = tmp_path / "loose.env"
    loose.write_text("POSTGRES_PASSWORD=a\nPOSTGRES_APP_PASSWORD=b\n")
    loose.chmod(0o644)
    assert load_or_create_credentials(loose, tmp_path / "repo") == {"POSTGRES_PASSWORD": "a", "POSTGRES_APP_PASSWORD": "b"}
    assert oct(loose.stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("name", ["docker-compose.yml", ".env"])
def test_compose_refuses_linked_host_files(tmp_path, name):
    from aba.runtime import ComposeInvalid

    docker, stack, repo = compose_stack(tmp_path, {})
    (repo / name).unlink(missing_ok=True)
    (repo / name).symlink_to(tmp_path / "secret")
    for action in (stack.resolved_config, lambda: stack.up(60), lambda: stack.build(60)):
        with pytest.raises(ComposeInvalid, match="is a link"):
            action()
    stack.down()  # teardown still works
