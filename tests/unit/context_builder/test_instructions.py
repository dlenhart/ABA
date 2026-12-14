import pytest

from aba.context_builder.aba_rules import ABA_RULES
from aba.context_builder.instructions import ABA_HEADING, PROJECT_HEADING, USER_HEADING, build_instructions_file


@pytest.fixture()
def paths(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    user = tmp_path / "home" / "CLAUDE.md"
    user.parent.mkdir()
    return repo, user, tmp_path / "control" / "instructions.md"


def test_instructions_order_and_headings(paths):
    repo, user, destination = paths
    user.write_text("# Global\nEarly returns.")
    (repo / "CLAUDE.md").write_text("# Project\nUse SQLite.")
    text = build_instructions_file(user, repo, destination).read_text()
    assert text.index(USER_HEADING) < text.index("Early returns.") < text.index(PROJECT_HEADING)
    assert text.index("Use SQLite.") < text.index(ABA_HEADING)


def test_aba_rules_come_last(paths):
    repo, user, destination = paths
    user.write_text("rules")
    text = build_instructions_file(user, repo, destination).read_text()
    assert text.rstrip().endswith(ABA_RULES.strip().splitlines()[-1])


def test_missing_claude_md_files_are_skipped(paths):
    repo, user, destination = paths
    text = build_instructions_file(user, repo, destination).read_text()
    assert USER_HEADING not in text and PROJECT_HEADING not in text
    assert ABA_HEADING in text


def test_destination_inside_repo_raises(paths):
    repo, user, _ = paths
    with pytest.raises(ValueError):
        build_instructions_file(user, repo, repo / "instructions.md")
