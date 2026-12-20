"""The Claude Code plugin: its manifests, the `/aba:plan` skill's templates, and how they fit `aba check`."""

import json
import re
import shlex
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

from aba.verify import check_plan_files, parse_junit
from tests.helpers import database_recipes, edit_plan, make_checkable_repo

ROOT = Path(__file__).parents[1]
PLUGIN_MANIFEST = ROOT / ".claude-plugin" / "plugin.json"
MARKETPLACE = ROOT / ".claude-plugin" / "marketplace.json"
PLAN_SKILL = ROOT / "skills" / "plan"
PLAYWRIGHT_TEMPLATE = PLAN_SKILL / "templates" / "playwright.config.ts"
CONFTEST_TEMPLATE = PLAN_SKILL / "templates" / "conftest.py"
PLACEHOLDER = re.compile(r"\{\{[A-Z_]+\}\}")


def test_manifests_agree():
    plugin = json.loads(PLUGIN_MANIFEST.read_text())
    marketplace = json.loads(MARKETPLACE.read_text())
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert plugin["name"] == "aba"
    assert plugin["version"] == project["version"]  # the skills and the `aba` they call ship together
    assert [(entry["name"], entry["source"]) for entry in marketplace["plugins"]] == [("aba", "./")]


def test_every_placeholder_is_documented_in_the_skill():
    skill = (PLAN_SKILL / "SKILL.md").read_text()
    placeholders = {match for template in (PLAN_SKILL / "templates").iterdir()
                    for match in PLACEHOLDER.findall(template.read_text())}
    assert placeholders == {"{{APP_PORT}}", "{{START_COMMAND}}", "{{CLI_COMMAND}}"}
    assert all(placeholder in skill for placeholder in placeholders)


def test_skill_links_resolve():
    for skill_file in (ROOT / "skills").glob("*/*.md"):
        text = skill_file.read_text()
        for link in re.findall(r"\]\(([^)#]+)\)", text):
            assert (skill_file.parent / link).is_file(), f"{skill_file} links to missing {link}"
        for plugin_path in re.findall(r"\$\{CLAUDE_PLUGIN_ROOT\}/([\w./-]+)", text):
            assert (ROOT / plugin_path).exists(), f"{skill_file} names missing {plugin_path}"


def test_skills_share_one_build_procedure():
    resume = (ROOT / "skills" / "resume" / "SKILL.md").read_text()
    plan = (PLAN_SKILL / "SKILL.md").read_text()
    assert "${CLAUDE_PLUGIN_ROOT}/skills/plan/build.md" in resume
    assert "[build.md](build.md)" in plan
    build = (PLAN_SKILL / "build.md").read_text()
    feature = (ROOT / "skills" / "feature" / "SKILL.md").read_text()
    assert "${CLAUDE_PLUGIN_ROOT}/skills/plan/build.md" in feature
    # The approval, the run steps, and the exit table live only in build.md.
    for marker in ("run_in_background", "| Exit | Meaning |", "aba approve . --yes --commit --by \"<name>\""):
        assert marker in build and marker not in plan and marker not in feature
    assert "run_in_background" not in resume and "| Exit | Meaning |" not in resume


def test_feature_skill_example_matches_the_plan_contract(tmp_path):
    from aba.plan import Item

    skill = (ROOT / "skills" / "feature" / "SKILL.md").read_text()
    example = skill.partition("```yaml\n")[2].partition("```")[0]
    fields = set(re.findall(r"^\s+(?:- )?(\w+):", example, re.MULTILINE))
    assert fields == set(Item.model_fields)


def test_playwright_template_honors_the_contract():
    text = PLAYWRIGHT_TEMPLATE.read_text()
    assert "const appUrl = process.env.ABA_APP_URL;" in text
    assert "webServer: appUrl ? undefined :" in text
    assert "baseURL: appUrl ?? localUrl" in text
    assert "reporter: [['line'], ['junit', { outputFile: process.env.ABA_REPORT_PATH }]]" in text
    assert "port: {{APP_PORT}}" in text and "url: localUrl" not in text
    assert "outputDir: '/tmp/" in text
    assert "testMatch: ['**/*.spec.ts', '**/*.test.ts']" in text


def _run_acceptance_with_conftest(tmp_path: Path, cli_command: str, tests: dict[str, str]):
    """Fill the conftest template, write `tests` (path under tests/acceptance -> source), and run
    pytest the way a cli plan's acceptance command does. Returns the finished process and the report."""
    acceptance = tmp_path / "app with space" / "tests" / "acceptance"
    acceptance.mkdir(parents=True)
    (acceptance / "conftest.py").write_text(CONFTEST_TEMPLATE.read_text().replace("{{CLI_COMMAND}}", cli_command))
    for relative, source in tests.items():
        (acceptance / relative).parent.mkdir(parents=True, exist_ok=True)
        (acceptance / relative).write_text(source)
    report = tmp_path / "report.xml"
    finished = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/acceptance", "-p", "no:cacheprovider", "--import-mode=importlib",
         f"--junitxml={report}"],
        cwd=acceptance.parents[1], capture_output=True, text=True, check=False,
    )
    return finished, report


def _scenario_test(scenario: str, arguments: str, expected_output: str) -> str:
    return (
        "import pytest\n\n"
        f"@pytest.mark.parametrize('scenario', ['{scenario}'])\n"
        "def test_runs(run_cli, scenario):\n"
        f"    result = run_cli({arguments})\n"
        f"    assert (result.returncode, result.stdout.strip()) == (0, {expected_output!r})\n"
    )


def test_conftest_template_runs_a_command_and_reports(tmp_path):
    command = f"{shlex.quote(sys.executable)} -c \"import sys; print(len(sys.argv) - 1)\""
    finished, report = _run_acceptance_with_conftest(tmp_path, command, {
        "I1/test_cli.py": _scenario_test("S1", "'a', 'b'", "2"),
        "I2/test_cli.py": _scenario_test("S2", "'a'", "1"),  # same file name in another item's folder
    })
    assert finished.returncode == 0, finished.stdout + finished.stderr
    cases = parse_junit(report.read_text()).cases
    assert sorted((case.outcome, case.name[-4:]) for case in cases) == [("passed", "[S1]"), ("passed", "[S2]")]


def test_conftest_template_allows_braces_in_the_command(tmp_path):
    command = f"{shlex.quote(sys.executable)} -c \"print(len({{'a': 1}}))\""
    finished, _ = _run_acceptance_with_conftest(tmp_path, command, {"I1/test_cli.py": _scenario_test("S1", "", "1")})
    assert finished.returncode == 0, finished.stdout + finished.stderr


def test_conftest_template_passes_the_repo_root_to_the_command(tmp_path):
    conftest = tmp_path / "tests" / "acceptance" / "conftest.py"
    namespace: dict = {"__file__": str(conftest)}
    exec(CONFTEST_TEMPLATE.read_text().replace("{{CLI_COMMAND}}", "tool --project {repo}"), namespace)
    assert namespace["REPO_ROOT"] == tmp_path.resolve()


def test_filled_templates_pass_aba_check(tmp_path):
    web = make_checkable_repo(tmp_path / "web")
    filled = PLAYWRIGHT_TEMPLATE.read_text().replace("{{APP_PORT}}", "3000").replace("{{START_COMMAND}}", "npm start")
    (web / "tests/acceptance/playwright.config.ts").write_text(filled)
    assert check_plan_files(web) == []

    cli = make_checkable_repo(tmp_path / "cli")
    (cli / "tests/acceptance/playwright.config.ts").unlink()
    (cli / "tests/acceptance/conftest.py").write_text(CONFTEST_TEMPLATE.read_text().replace("{{CLI_COMMAND}}", "wc -w"))

    def make_cli(document):
        document.update(app_kind="cli")
        document.pop("package")
        document["run"]["acceptance_tests"] = "pytest tests/acceptance --junitxml=$ABA_REPORT_PATH"
    edit_plan(cli, make_cli)
    assert check_plan_files(cli) == []


def test_wheel_carries_the_prompts_and_the_workbench(tmp_path):
    """`/aba:plan` tells users to `uv tool install` the plugin's copy, which installs the wheel, not
    the checkout: everything ABA reads at run time must be inside the package."""
    subprocess.run(["uv", "build", "--wheel", "-q", "-o", str(tmp_path), str(ROOT)], check=True)
    [wheel] = tmp_path.glob("aba-*.whl")
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
    expected = {f"aba/prompts/{role}.md" for role in ("coder", "reviewer", "qa", "test_reviewer")} | {"aba/workbench/base.Dockerfile"}
    assert expected <= names


def test_database_recipes_fit_the_plan_contract(tmp_path):
    recipes = database_recipes()
    assert [[service["name"] for service in recipe] for recipe in recipes] == [["postgres", "redis"], ["mysql"], ["mariadb"], ["mongodb"]]
    for number, recipe in enumerate(recipes):
        repo = make_checkable_repo(tmp_path / str(number))
        edit_plan(repo, lambda document: document.update(services=recipe))
        assert check_plan_files(repo) == []
