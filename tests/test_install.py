"""`scripts/install.sh`, run against stand-in `uname`, `uv`, and `aba` commands that log their arguments,
so nothing is installed."""

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "install.sh"


class Installer:
    def __init__(self, tmp_path: Path):
        self.repo = tmp_path / "aba"
        (self.repo / "scripts").mkdir(parents=True)
        shutil.copy(SCRIPT, self.repo / "scripts" / "install.sh")
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.log = tmp_path / "calls.log"
        self.stub("uname", 'echo "${STUB_SYSTEM:-Darwin}"')
        self.tool_dir = tmp_path / "uv-tools"
        self.stub("uv", 'if [ "$1 $2" = "tool dir" ]; then echo "$STUB_TOOL_DIR"; else echo "uv $*" >> "$STUB_LOG"; fi')
        self.stub("aba", 'echo "aba $*" >> "$STUB_LOG"; exit "${STUB_ABA_EXIT:-0}"')

    def stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def remove(self, name: str) -> None:
        (self.bin / name).unlink()

    def run(self, *arguments: str, **environment: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["/bin/sh", str(self.repo / "scripts" / "install.sh"), *arguments],
            env={"PATH": f"{self.bin}:/usr/bin:/bin", "STUB_LOG": str(self.log), "STUB_TOOL_DIR": str(self.tool_dir),
                 **environment},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        )

    def record_editable_install(self, checkout: str) -> None:
        receipt = self.tool_dir / "aba" / "uv-receipt.toml"
        receipt.parent.mkdir(parents=True)
        receipt.write_text(f'[tool]\nrequirements = [{{ name = "aba", editable = "{checkout}" }}]\n')

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture()
def installer(tmp_path):
    return Installer(tmp_path)


def test_refuses_anything_but_macos(installer):
    finished = installer.run(STUB_SYSTEM="Linux")
    assert finished.returncode == 1 and "macOS only" in finished.stderr
    assert installer.calls() == []


def test_names_the_uv_install_when_uv_is_missing(installer):
    installer.remove("uv")
    finished = installer.run()
    assert finished.returncode == 1 and "brew install uv" in finished.stderr


def test_installs_editable_from_a_git_checkout(installer):
    (installer.repo / ".git").mkdir()
    finished = installer.run("--no-build-image")
    assert finished.returncode == 0
    assert installer.calls()[0] == f"uv tool install --quiet --editable --reinstall {installer.repo}"
    assert "editable" in finished.stdout


def test_installs_a_fixed_copy_from_the_plugin(installer):
    finished = installer.run("--no-build-image")
    assert installer.calls()[0] == f"uv tool install --quiet --reinstall {installer.repo}"
    assert "fixed copy" in finished.stdout


def test_reports_aba_missing_from_path(installer):
    installer.remove("aba")
    finished = installer.run("--no-build-image")
    assert finished.returncode == 1 and "uv tool update-shell" in finished.stderr


def test_ends_with_doctor_and_takes_its_result(installer):
    finished = installer.run("--no-build-image", STUB_ABA_EXIT="1")
    assert installer.calls()[-1] == "aba doctor"
    assert finished.returncode == 1


def test_build_image_flag_reaches_doctor(installer):
    installer.run("--build-image")
    assert installer.calls()[-1] == "aba doctor --build-image"


def test_without_a_terminal_it_does_not_ask_or_build(installer):
    finished = installer.run()
    assert "[y/N]" not in finished.stdout
    assert installer.calls()[-1] == "aba doctor"


def test_rejects_unknown_options(installer):
    finished = installer.run("--yes")
    assert finished.returncode == 2 and installer.calls() == []


def test_a_copy_does_not_replace_an_editable_install(installer):
    installer.record_editable_install("/Users/me/aba (clone)")
    finished = installer.run("--no-build-image")
    assert finished.returncode == 1
    assert "aba is installed editable from /Users/me/aba (clone)" in finished.stderr
    assert installer.calls() == []


def test_replace_editable_lets_a_copy_replace_it(installer):
    installer.record_editable_install("/Users/me/aba")
    assert installer.run("--no-build-image", "--replace-editable").returncode == 0
    assert installer.calls()[0] == f"uv tool install --quiet --reinstall {installer.repo}"


def test_a_checkout_reinstalls_over_an_editable_install(installer):
    (installer.repo / ".git").mkdir()
    installer.record_editable_install("/Users/me/aba")
    assert installer.run("--no-build-image").returncode == 0
    assert "--editable" in installer.calls()[0]


def test_works_with_cdpath_set(installer):
    assert installer.run("--no-build-image", CDPATH="/tmp").returncode == 0
