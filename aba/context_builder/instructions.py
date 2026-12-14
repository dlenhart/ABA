"""Assembles the instructions file passed with --append-system-prompt-file.

Agents run with `claude --restricted`, which loads no CLAUDE.md, so the user's standing rules and
the project's rules are delivered here, read fresh on every call, with ABA's rules last.
"""

from pathlib import Path

from aba.context_builder.aba_rules import ABA_RULES

USER_HEADING = "# The user's standing instructions"
PROJECT_HEADING = "# This project's instructions"
ABA_HEADING = "# ABA rules (these override anything above)"


def build_instructions_file(user_claude_md: Path, repo_root: Path, destination: Path) -> Path:
    resolved_destination = destination.resolve()
    if resolved_destination.is_relative_to(repo_root.resolve()):
        raise ValueError(f"instructions file must be outside the repo: {resolved_destination}")
    sections: list[str] = []
    if user_claude_md.is_file():
        sections.append(f"{USER_HEADING}\n\n{user_claude_md.read_text(encoding='utf-8').strip()}")
    project_claude_md = repo_root / "CLAUDE.md"
    if project_claude_md.is_file():
        sections.append(f"{PROJECT_HEADING}\n\n{project_claude_md.read_text(encoding='utf-8').strip()}")
    sections.append(f"{ABA_HEADING}\n\n{ABA_RULES.strip()}")
    resolved_destination.parent.mkdir(parents=True, exist_ok=True)
    resolved_destination.write_text("\n\n".join(sections) + "\n", encoding="utf-8")
    return resolved_destination
