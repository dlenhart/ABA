import re
import subprocess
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

def test_unreachable_daemon_raises(monkeypatch):
    def fake_run(*arguments, **keywords):
        return subprocess.CompletedProcess(arguments, 1, "", "Cannot connect to the Docker daemon at unix:///x")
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

CREDENTIALS = {"POSTGRES_PASSWORD": "pw"}
FAILED = DockerResult(1, "", "boom", False)


def started_services(*services, docker=None):
    docker = docker or FakeDocker()
    manager = ServiceManager(docker, "aba-recipes-workbench", CREDENTIALS, sleep=lambda seconds: None)
    return docker, manager.start(services)


def test_postgres_run_arguments():
    docker, _ = started_services(Service(name="postgres", version="16"))
    assert docker.commands("run") == [[
        "run", "-d", "--name", "aba-recipes-postgres", "--network", "aba-recipes-net",
        "-v", "aba-recipes-postgres-data:/var/lib/postgresql/data",
        "-e", "POSTGRES_USER=aba", "-e", "POSTGRES_PASSWORD=pw", "-e", "POSTGRES_DB=app", "postgres:16"]]
    assert not any("-p" in call for call in docker.calls)


def test_postgres_18_uses_new_data_directory():
    docker, _ = started_services(Service(name="postgres", version="18"))
    assert "aba-recipes-postgres-data:/var/lib/postgresql" in docker.commands("run")[0]


def test_redis_run_arguments():
    docker, _ = started_services(Service(name="redis", version="7"))
    assert docker.commands("run")[0] == ["run", "-d", "--name", "aba-recipes-redis", "--network", "aba-recipes-net",
                                         "-v", "aba-recipes-redis-data:/data", "redis:7"]


def test_environment_urls():
    _, environment = started_services(Service(name="postgres", version="16"), Service(name="redis", version="7"))
    assert environment == {"DATABASE_URL": "postgresql://aba:pw@aba-recipes-postgres:5432/app",
                           "REDIS_URL": "redis://aba-recipes-redis:6379/0"}


def test_leftover_container_is_replaced():
    docker, _ = started_services(Service(name="redis", version="7"))
    removal, start = docker.calls.index(["rm", "-f", "aba-recipes-redis"]), docker.calls.index(docker.commands("run")[0])
    assert removal < start


def test_health_timeout_raises(monkeypatch):
    import aba.runtime as runtime

    monkeypatch.setattr(runtime, "SERVICE_STARTUP_TIMEOUT_SECONDS", 0.05)
    docker = FakeDocker(responses={"exec aba-recipes-postgres": [FAILED] * 1_000_000})
    with pytest.raises(ServiceFailedToStart):
        started_services(Service(name="postgres", version="16"), docker=docker)


def test_credentials_file_mode_600_and_reused(tmp_path):
    path = tmp_path / "control" / "services.env"
    first = load_or_create_credentials(path, tmp_path / "repo")
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert load_or_create_credentials(path, tmp_path / "repo") == first
    assert len(first["POSTGRES_PASSWORD"]) >= 24


def test_credentials_never_inside_repo(tmp_path):
    with pytest.raises(ValueError):
        load_or_create_credentials(tmp_path / "repo" / "services.env", tmp_path / "repo")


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
    assert ["rm", "-f", name] == docker.calls[-4]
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
        "inspect -f {{json .NetworkSettings.Networks}}": [DockerResult(0, '{"proj_default": {}, "proj_back": {}}', "", False)],
    })
    stack.connect("aba-app-workbench", "web")
    assert docker.commands("network connect") == [
        ["network", "connect", "proj_back", "aba-app-workbench"], ["network", "connect", "proj_default", "aba-app-workbench"]]
    stack.down()
    assert docker.commands("network disconnect") == [
        ["network", "disconnect", "-f", "proj_back", "aba-app-workbench"],
        ["network", "disconnect", "-f", "proj_default", "aba-app-workbench"]]
    assert any(call[-3:] == ["down", "-v", "--remove-orphans"] for call in docker.calls)
    label = "label=com.docker.compose.project=aba-app-12345678-final"
    assert ["ps", "-aq", "--filter", label] in docker.calls and ["volume", "ls", "-q", "--filter", label] in docker.calls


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
