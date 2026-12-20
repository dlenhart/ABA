import pytest
import secrets

from aba.runtime import CliDockerClient, PLAYWRIGHT_VERSION, image_recipe


pytestmark = pytest.mark.docker


PYTHON_WORKBENCH_DOCKERFILE = """# python: uv, and the requested Python from uv's managed builds, first on PATH.
ARG PYTHON_VERSION=3.12
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python UV_LINK_MODE=copy
RUN set -eux; \
    uv python install "$PYTHON_VERSION"; \
    interpreter="$(uv python find "$PYTHON_VERSION")"; \
    ln -sf "$interpreter" /usr/local/bin/python3; \
    ln -sf "$interpreter" /usr/local/bin/python; \
    python3 --version
"""


def test_image_with_app_dockerfile_builds_and_runs(tmp_path):
    (tmp_path / "aba").mkdir()
    (tmp_path / "aba" / "workbench.Dockerfile").write_text(PYTHON_WORKBENCH_DOCKERFILE)
    docker = CliDockerClient()
    recipe = image_recipe(tmp_path)
    build = docker.run(["build", "-t", recipe.tag, "-"], timeout_seconds=1800, stdin=recipe.dockerfile)
    assert build.succeeded, build.stderr[-3000:]
    check = docker.run(
        ["run", "--rm", recipe.tag, "sh", "-c", "python3 --version; node --version; echo $ABA_PLAYWRIGHT_VERSION"],
        timeout_seconds=120,
    )
    lines = check.stdout.split()
    assert check.succeeded, check.stderr
    assert "3.12" in check.stdout
    assert lines[-1] == PLAYWRIGHT_VERSION


# --- services, workbench, session against real Docker ---

import subprocess  # noqa: E402
import time  # noqa: E402

from aba.plan import DescribedService, Service, load_plan  # noqa: E402
from aba.repository import ControlDirectory, HardenedGit  # noqa: E402
from aba.runtime import (  # noqa: E402
    DescribedServiceStrategy,
    DockerWorkbench,
    ServiceFailedToStart,
    ServiceManager,
    WorkbenchSession,
    generate_credentials,
    remove_leftover_workbench,
    try_services,
    workbench_name_for,
)
from aba.verify import IntegrityGuard  # noqa: E402
from tests.helpers import approve_plan, copy_valid_plan_repo, database_recipes, edit_plan, run_git  # noqa: E402


def test_postgres_and_redis_become_healthy_and_stop():
    docker = CliDockerClient()
    credentials = {"POSTGRES_PASSWORD": "test-password", "POSTGRES_APP_PASSWORD": "test-app-password-0123"}
    manager = ServiceManager(docker, "aba-dockertest-workbench", credentials)
    try:
        manager.ensure_network()
        environment = manager.start((Service(name="postgres", version="16"), Service(name="redis", version="7")))
        assert environment["DATABASE_URL"].startswith("postgresql://app:test-app-password-0123@aba-dockertest-postgres")
        # The app's role, connecting the way the app does (over the network, so the password is
        # checked): not a superuser, and it can create tables in its database.
        as_app = ["docker", "run", "--rm", "--network", "aba-dockertest-net", "postgres:16",
                  "psql", environment["DATABASE_URL"], "-tA", "-v", "ON_ERROR_STOP=1", "-c"]
        wrong_password = subprocess.run(
            ["docker", "run", "--rm", "--network", "aba-dockertest-net", "postgres:16", "psql",
             environment["DATABASE_URL"].replace("test-app-password-0123", "wrong"), "-c", "SELECT 1"],
            capture_output=True, text=True)
        assert wrong_password.returncode != 0 and "password authentication failed" in wrong_password.stderr
        is_superuser = subprocess.run([*as_app, "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"],
                                      capture_output=True, text=True)
        assert is_superuser.stdout.strip() == "f", is_superuser.stderr
        table = f"recipes_{secrets.token_hex(4)}"  # the volume outlives the test, by design
        created = subprocess.run([*as_app, f"CREATE TABLE {table} (title text); DROP TABLE {table}"],
                                 capture_output=True, text=True)
        assert created.returncode == 0, created.stderr
        program = subprocess.run([*as_app, "COPY (SELECT 1) TO PROGRAM 'true'"], capture_output=True, text=True)
        assert program.returncode != 0 and "permission denied" in program.stderr.lower()
        # A second start (the volume and the role exist) still works.
        manager.stop_all()
        manager.start((Service(name="postgres", version="16"),))
    finally:
        manager.stop_all()
        manager.remove_network()
    assert "aba-dockertest-postgres" not in subprocess.run(["docker", "ps", "-a"], capture_output=True, text=True).stdout


# Run by a client in another container, as the app would: create a row, then read it after a restart.
DATABASE_CLIENTS = {
    "mysql": ("mysql:8.4", "mysql -h aba-mysql -uapp -p{password} app -N -e \"{query}\""),
    "mariadb": ("mariadb:11.4", "mariadb -h aba-mariadb -uapp -p{password} app -N -e \"{query}\""),
    "mongodb": ("mongo:8.0", "mongosh --quiet \"$MONGODB_URL\" --eval \"{query}\""),
}
SQL = ("CREATE TABLE notes (text VARCHAR(20)); INSERT INTO notes VALUES ('kept')", "SELECT text FROM notes")
DATABASE_QUERIES = {
    "mysql": SQL, "mariadb": SQL,
    "mongodb": ("db.notes.insertOne({text: 'kept'})", "db.notes.findOne().text"),
}


@pytest.mark.parametrize("name", list(DATABASE_CLIENTS))
def test_database_recipe_accepts_the_app_and_keeps_its_data(name):
    [service] = [DescribedService.model_validate(service) for recipe in database_recipes() for service in recipe
                 if service["name"] == name]
    docker = CliDockerClient()
    credentials = generate_credentials((service,))
    manager = ServiceManager(docker, "aba-dockertest-recipes-workbench", credentials)

    def run_query(query: str):
        image, command = DATABASE_CLIENTS[name]
        filled = command.format(password=credentials[f"{name}.password"], query=query)
        variables = [argument for key, value in environment.items() for argument in ("-e", f"{key}={value}")]
        return docker.run(["run", "--rm", "--network", manager.network, *variables, "--entrypoint", "sh", image, "-c", filled], 120)

    try:
        manager.ensure_network()
        write, read = DATABASE_QUERIES[name]
        environment = manager.start((service,))
        written = run_query(write)
        assert written.succeeded, written.stderr
        manager.stop_all()
        environment = manager.start((service,))
        assert run_query(read).stdout.strip() == "kept"
    finally:
        manager.stop_all()
        docker.run(["volume", "rm", "-f", f"aba-dockertest-recipes-{name}-data"], 60)
        manager.remove_network()


@pytest.mark.parametrize("name, variable", [
    ("mysql", "MYSQL_PASSWORD"), ("mariadb", "MARIADB_PASSWORD"), ("mongodb", "MONGO_INITDB_ROOT_PASSWORD")])
def test_database_recipe_is_not_ready_when_the_app_cannot_log_in(tmp_path, monkeypatch, name, variable):
    monkeypatch.setattr(DescribedServiceStrategy, "startup_timeout_seconds", 45)
    [recipe] = [service for recipe in database_recipes() for service in recipe if service["name"] == name]
    recipe["environment"][variable] = "another-password"
    with pytest.raises(ServiceFailedToStart, match="was not healthy"):
        try_services(CliDockerClient(), copy_valid_plan_repo(tmp_path / "repo"), (DescribedService.model_validate(recipe),))


@pytest.mark.parametrize("changes, problem", [
    ({}, None),
    ({"command": ("--no-such-option",)}, "stopped by itself"),
    ({"port": 6380}, "was not healthy"),  # a wrong port is caught although its own health check passes
])
def test_trial_of_a_service_leaves_nothing_behind(tmp_path, monkeypatch, changes, problem):
    monkeypatch.setattr(DescribedServiceStrategy, "startup_timeout_seconds", 10)
    service = DescribedService(name="cache", image="redis:7", port=6379, data="/data", health=("redis-cli", "ping"),
                               connection={"CACHE_URL": "redis://{host}:{port}"}).model_copy(update=changes)
    repo = copy_valid_plan_repo(tmp_path / "repo")
    if problem is None:
        try_services(CliDockerClient(), repo, (service,))
    else:
        with pytest.raises(ServiceFailedToStart, match=problem):
            try_services(CliDockerClient(), repo, (service,))
    trial = workbench_name_for(repo).removesuffix("-workbench")
    for listing in (["ps", "-a"], ["volume", "ls"], ["network", "ls"]):
        assert trial not in CliDockerClient().run(listing, 30).stdout


@pytest.fixture()
def alpine_workbench(tmp_path):
    docker = CliDockerClient()
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q")
    (repo / "aba").mkdir()
    (repo / "aba" / "plan.yaml").write_text("plan: original\n")
    docker.run(["network", "create", "aba-repo-net"], 30)
    workbench = DockerWorkbench(docker, repo, tmp_path / "reports", "alpine", "aba-repo-net", {})
    workbench.start()
    yield workbench, repo
    workbench.stop()
    docker.run(["network", "rm", "aba-repo-net"], 30)


def test_execute_runs_in_workspace(alpine_workbench):
    workbench, repo = alpine_workbench
    result = workbench.execute("pwd && echo hi > made.txt", {}, 30)
    assert result.exit_code == 0 and "/workspace" in result.output_tail
    assert (repo / "made.txt").read_text() == "hi\n"


def test_quiesce_stops_background_writer(alpine_workbench):
    workbench, repo = alpine_workbench
    workbench.execute("nohup sh -c 'while true; do date >> /workspace/tick; sleep 0.2; done' >/dev/null 2>&1 &", {}, 30)
    time.sleep(1)
    workbench.quiesce()
    size = (repo / "tick").stat().st_size
    time.sleep(1)
    assert (repo / "tick").stat().st_size == size
    assert workbench.execute("echo still alive", {}, 30).exit_code == 0


def test_quiesce_is_quick_with_zombies_and_spares_the_workbench(alpine_workbench):
    """A killed process whose parent never collects it stays a zombie; it must not look alive."""
    workbench, _ = alpine_workbench
    workbench.execute("nohup sh -c '(exit 0) & exec sleep 300' >/dev/null 2>&1 &", {}, 30)
    time.sleep(0.5)
    started = time.monotonic()
    workbench.quiesce()
    assert time.monotonic() - started < 5
    assert "sleep 300" not in workbench.execute("cat /proc/[0-9]*/cmdline | tr '\\0' ' '", {}, 30).output_tail


def test_timeout_leaves_nothing_running(alpine_workbench):
    workbench, repo = alpine_workbench
    result = workbench.execute("while true; do date >> /workspace/tock; sleep 0.2; done", {}, 2)
    assert result.timed_out
    size = (repo / "tock").stat().st_size
    time.sleep(1)
    assert (repo / "tock").stat().st_size == size


def test_protected_paths_read_only(alpine_workbench):
    workbench, repo = alpine_workbench
    result = workbench.execute("echo hacked > /workspace/aba/plan.yaml", {}, 30)
    assert result.exit_code != 0
    assert (repo / "aba" / "plan.yaml").read_text() == "plan: original\n"


def test_discard_while_workbench_is_running(alpine_workbench, tmp_path):
    """The protected folders ABA mounts (an empty `.claude/` in particular) are in use until the
    workbench stops, so discarding a step must not try to delete them."""
    workbench, repo = alpine_workbench
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "plan")
    hooks = tmp_path / "empty-hooks"
    hooks.mkdir()
    git = HardenedGit(repo, hooks, IntegrityGuard(repo))
    workbench.execute("mkdir -p /workspace/src && echo x > /workspace/src/new.py", {}, 30)
    assert (repo / ".claude").is_dir() and (repo / "src/new.py").exists()
    git.discard_uncommitted_changes()
    assert not (repo / "src").exists()
    assert (repo / ".claude").is_dir()
    assert workbench.execute("touch /workspace/.claude/settings.json", {}, 30).exit_code != 0
    assert not (repo / ".claude/settings.json").exists()


def test_discard_of_tests_when_none_are_committed(alpine_workbench, tmp_path):
    """QA's first tests may be all there is in the mounted folder: they go, the folder stays."""
    workbench, repo = alpine_workbench
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "plan")
    hooks = tmp_path / "empty-hooks"
    hooks.mkdir()
    git = HardenedGit(repo, hooks, IntegrityGuard(repo))
    (repo / "tests/acceptance/I1").mkdir(parents=True)
    (repo / "tests/acceptance/I1/test_x.py").write_text("x")
    git.discard_uncommitted_changes()
    assert (repo / "tests/acceptance").is_dir() and not any((repo / "tests/acceptance").iterdir())


def test_resume_while_leftover_workbench_is_running(alpine_workbench, tmp_path):
    """A closed session can leave its workbench running; resuming removes it, then stashes."""
    _, repo = alpine_workbench
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "plan")
    hooks = tmp_path / "empty-hooks"
    hooks.mkdir()
    (repo / "tests/acceptance/I1").mkdir(parents=True)
    (repo / "tests/acceptance/I1/test_x.py").write_text("x")
    git = HardenedGit(repo, hooks, IntegrityGuard(repo))
    remove_leftover_workbench(CliDockerClient(), repo)
    assert git.save_uncommitted_changes("cut off")
    assert "test_x.py" in run_git(repo, "stash", "show", "--include-untracked", "--name-only")


def test_second_session_after_crash_starts_cleanly(tmp_path):
    repo = copy_valid_plan_repo(tmp_path / "repo")
    edit_plan(repo, lambda document: document.update(services=[{"name": "redis", "version": "7"}]))
    approve_plan(repo)
    docker = CliDockerClient()
    control = ControlDirectory(tmp_path / "control", repo)
    # A hard crash: enter without ever exiting, so the containers and network really are left behind.
    WorkbenchSession(docker, load_plan(repo), repo, control).__enter__()
    with WorkbenchSession(docker, load_plan(repo), repo, control) as workbench:
        result = workbench.execute("redis-cli -u $REDIS_URL ping", {}, 30)
        assert "PONG" in result.output_tail
    leftovers = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True).stdout
    assert workbench.name.removesuffix("-workbench") not in leftovers


def test_gate_leftover_writer_is_stopped(alpine_workbench):
    from aba.plan import RunCommands
    from aba.verify import _run_tests

    workbench, repo = alpine_workbench
    command = ("nohup sh -c 'while true; do date >> /workspace/server.log; sleep 0.2; done' >/dev/null 2>&1 & "
               "echo '<testsuites><testcase name=\"a\"/></testsuites>' > $ABA_REPORT_PATH")
    report, failure = _run_tests(workbench, command, "unit.xml", "unit tests")
    assert failure is None
    size = (repo / "server.log").stat().st_size
    time.sleep(1)
    assert (repo / "server.log").stat().st_size == size


# --- compose (Plan 4) ---

from pathlib import Path  # noqa: E402
import shutil  # noqa: E402

HELLO_WEB = Path(__file__).parent / "fixtures" / "apps" / "hello_web"


def test_resolved_compose_of_fixture_app_passes(tmp_path):
    from aba.runtime import ComposeStack
    from aba.verify import check_compose_config

    repo = tmp_path / "hello_web"
    shutil.copytree(HELLO_WEB, repo)
    stack = ComposeStack(CliDockerClient(), repo, "aba-compose-test", None)
    stack.require_compose()
    assert check_compose_config(stack.resolved_config(), repo) == []


# --- the final pass against the real workbench image (Plan 4) ---

from contextlib import contextmanager  # noqa: E402


def hello_web_repo(tmp_path, change=None) -> Path:
    repo = tmp_path / "hello_web"
    shutil.copytree(HELLO_WEB, repo)
    if change:
        change(repo)
    run_git(repo, "init", "-q")
    approve_plan(repo)
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "app")
    return repo


@contextmanager
def real_workbench(repo, tmp_path):
    control = ControlDirectory(tmp_path / "control", repo).create()
    with WorkbenchSession(CliDockerClient(), load_plan(repo), repo, control) as workbench:
        yield workbench, control


# A fake AWS key for the scanners to find, assembled at run time so the repo itself holds no
# secret-shaped string for other scanners (GitHub's, a contributor's) to flag.
PLANTED_FAKE_KEY = "AKIA" + "QWERTYUIOPASDFGH"


def test_scanners_find_planted_secret_despite_suppressions(tmp_path):
    from aba.verify import run_output_scan

    def plant(repo):
        (repo / "config.py").write_text(f'aws_key = "{PLANTED_FAKE_KEY}"\n')
        (repo / ".gitleaksignore").write_text("config.py:aws-access-token:1\n")
        (repo / "tool.py").write_text("import subprocess\ndef run(c):\n    subprocess.call(c, shell=True)  # nosemgrep\n")
        shell = "import subprocess\ndef run(c):\n    subprocess.call(c, shell=True)\n"
        (repo / "vendor").mkdir()
        (repo / "vendor" / "hidden.py").write_text(shell)  # Semgrep's default ignore list skips vendor/
        (repo / "lib").mkdir()
        (repo / "lib" / ".semgrepignore").write_text("quiet.py\n")
        (repo / "lib" / "quiet.py").write_text(shell)

    repo = hello_web_repo(tmp_path, plant)
    with real_workbench(repo, tmp_path) as (workbench, _):
        result = run_output_scan(workbench)
    assert not result.gate.passed
    assert "config.py:1 aws-access-token" in result.gate.details
    assert "tool.py:3" in result.gate.details and "subprocess-shell-true" in result.gate.details
    assert "vendor/hidden.py:3" in result.gate.details and "lib/quiet.py:3" in result.gate.details
    assert PLANTED_FAKE_KEY not in result.gate.details


def final_check_for(repo, tmp_path):
    from aba.runtime import ComposeStack, final_project_name
    from aba.verify import run_final_check

    with real_workbench(repo, tmp_path) as (workbench, control):
        stack = ComposeStack(CliDockerClient(), repo, final_project_name(repo), control.root / "compose-final.override.yml")
        return run_final_check(workbench, load_plan(repo), stack), final_project_name(repo)


def leftovers(project: str) -> str:
    label = f"label=com.docker.compose.project={project}"
    return "".join(
        subprocess.run(["docker", *kind, "-q", "--filter", label], capture_output=True, text=True).stdout
        for kind in (["ps", "-a"], ["network", "ls"], ["volume", "ls"])
    )


def test_final_check_passes_for_hello_web(tmp_path):
    repo = hello_web_repo(tmp_path)
    result, project = final_check_for(repo, tmp_path)
    assert result.passed, "\n".join(f"{name}: {gate.summary}\n{gate.details}" for name, gate in result.sections)
    assert result.workbench_scenarios == {"S1": "passed"} and result.packaged_scenarios == {"S1": "passed"}
    assert result.app_url == "http://localhost:8000"
    assert leftovers(project) == ""


def test_baseline_check_passes_then_catches_a_hand_edit(tmp_path):
    from aba.verify import run_acceptance_gate, read_acceptance_test_names, run_baseline_check

    repo = hello_web_repo(tmp_path)
    with real_workbench(repo, tmp_path) as (workbench, _):
        plan = load_plan(repo)
        gates, names = run_baseline_check(workbench, plan, ("S1",))
        assert all(gate.passed for gate in gates), gates
        assert len(names) == 1 and "S1" in names[0]
        # A build's own gate runs in /workspace, the baseline in a fresh checkout: the names must agree.
        assert workbench.execute(f"({plan.run.install}) && ({plan.run.build})", {}, 600).exit_code == 0
        assert run_acceptance_gate(workbench, plan, ("S1",)).passed
        assert read_acceptance_test_names(workbench) == names
        (repo / "app.py").write_text((repo / "app.py").read_text().replace("hello, {name}", "goodbye, {name}"))
        run_git(repo, "commit", "-q", "-am", "hand edit")
        gates, names = run_baseline_check(workbench, plan, ("S1",))
        assert not all(gate.passed for gate in gates) and len(names) == 1


def test_browser_reaches_a_packaged_service_named_web(tmp_path):
    """Chromium forces HTTPS for the host name `web`, so ABA gives tests the container's address."""
    from aba.runtime import ComposeStack, final_project_name

    repo = hello_web_repo(tmp_path)
    package = load_plan(repo).package
    assert package.service == "web"
    with real_workbench(repo, tmp_path) as (workbench, control):
        stack = ComposeStack(CliDockerClient(), repo, final_project_name(repo), control.root / "compose-final.override.yml")
        stack.write_ports_reset_override(["web"])
        try:
            assert stack.up(120).succeeded
            address = stack.connect(workbench.name, "web")
            browser = "$(ls /ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell) --no-sandbox --dump-dom"
            by_address = workbench.execute(f"{browser} http://{address}:{package.port}/", {}, 60).output_tail
            by_name = workbench.execute(f"{browser} http://web:{package.port}/", {}, 60).output_tail
        finally:
            stack.down()
    assert "hello, world" in by_address, by_address
    assert "hello, world" not in by_name  # if this fails, Chromium changed and the address is no longer needed


def test_final_check_fails_for_privileged_compose(tmp_path):
    def privileged(repo):
        compose = repo / "docker-compose.yml"
        compose.write_text(compose.read_text().replace("    restart: unless-stopped", "    privileged: true"))

    repo = hello_web_repo(tmp_path, privileged)
    result, project = final_check_for(repo, tmp_path)
    packaged = dict(result.sections)["packaged run"]
    assert not packaged.passed and "services.web.privileged is not allowed" in packaged.details
    assert leftovers(project) == ""


def _capabilities(workbench) -> tuple[int, str]:
    status = workbench.execute("grep -E '^(CapEff|NoNewPrivs):' /proc/self/status", {}, 30).output_tail
    fields = dict(line.split(":\t") for line in status.strip().splitlines())
    return int(fields["CapEff"], 16), fields["NoNewPrivs"].strip()


def test_workbench_has_only_the_allowed_capabilities(alpine_workbench):
    workbench, _ = alpine_workbench
    effective, no_new_privileges = _capabilities(workbench)
    # Linux capability numbers: CHOWN 0, DAC_OVERRIDE 1, FOWNER 3, FSETID 4, KILL 5, SETGID 6, SETUID 7,
    # NET_BIND_SERVICE 10. The whole mask is compared, so nothing else (NET_RAW 13, ...) is there.
    assert effective == sum(1 << bit for bit in (0, 1, 3, 4, 5, 6, 7, 10))
    assert no_new_privileges == "1"


def test_workbench_root_can_still_chown_and_kill(alpine_workbench):
    workbench, _ = alpine_workbench
    # KILL is what lets root stop a process owned by another user (quiesce does this).
    result = workbench.execute("touch /tmp/owned && chown 1000:1000 /tmp/owned && "
                               "su -s /bin/sh nobody -c 'sleep 60' & sleep 0.5; "
                               "kill $(pgrep -u nobody sleep) && echo killed", {}, 30)
    assert result.exit_code == 0 and "killed" in result.output_tail
