"""Stage 3, policy gate: the roles and the permission rules that allow or block each agent action."""

import json
import re
from enum import StrEnum
from pathlib import Path


# --- roles ---
class Role(StrEnum):
    """An agent role in the code, review, QA loop."""

    CODER = "coder"
    REVIEWER = "reviewer"
    QA = "qa"


# --- policy ---
# Builds the Claude Code settings document that confines one agent call.
#
# This is the first of two boundaries; `claude --restricted` (applied by the runner) is the second.
# Rule syntax was verified in docs/verification/2026-12-claude-headless-findings.md.

PROTECTED_PATHS: tuple[str, ...] = (
    ".git",
    ".claude",
    "CLAUDE.md",
    "aba",
    "docs/architecture",
    "docs/product",
)
ACCEPTANCE_TEST_DIRECTORY: str = "tests/acceptance"

FILE_WRITING_TOOLS: tuple[str, ...] = ("Edit", "Write")
WEB_LOOKUP_TOOLS: tuple[str, ...] = ("WebFetch", "WebSearch")
WORKBENCH_NAME_PATTERN = re.compile(r"^aba-[a-z0-9-]+-workbench$")

_READING_TOOLS: tuple[str, ...] = ("Read", "Grep", "Glob")
TOOLS_BY_ROLE: dict[Role, tuple[str, ...]] = {
    Role.CODER: ("Bash", *FILE_WRITING_TOOLS, *_READING_TOOLS, *WEB_LOOKUP_TOOLS),
    Role.QA: ("Bash", *FILE_WRITING_TOOLS, *_READING_TOOLS, *WEB_LOOKUP_TOOLS),
    Role.REVIEWER: (*_READING_TOOLS, *WEB_LOOKUP_TOOLS),
}


class InvalidPolicyInput(ValueError):
    """Raised when a policy is requested for a repo or workbench that can't be confined safely."""


def path_rule(tool_name: str, path: Path, is_directory: bool) -> str:
    """Return a permission rule for `tool_name` on an absolute path.

    The leading `//` marks the path as absolute. Spaces and parentheses need no quoting.
    """
    if not path.is_absolute():
        raise InvalidPolicyInput(f"permission rules need an absolute path, got {path}")
    target = f"/{path.as_posix()}"
    if is_directory:
        target = f"{target}/**"
    return f"{tool_name}({target})"


def bash_rule_for_workbench(workbench_name: str) -> str:
    """Return the only Bash rule agents get: `docker exec` into this run's workbench."""
    _require_valid_workbench_name(workbench_name)
    return f"Bash(docker exec {workbench_name} *)"


def build_permission_settings(repo_root: Path, workbench_name: str, role: Role) -> dict:
    """Return the settings document for one agent call in `role`.

    Contains only `permissions.allow` and `permissions.deny`: headless Claude Code silently ignores
    a settings file that fails validation, so no unverified keys are added. The permission mode is
    set by command-line flag instead.
    """
    resolved_repo_root = _require_confinable_repo(repo_root)
    _require_valid_workbench_name(workbench_name)

    allow: list[str] = [*WEB_LOOKUP_TOOLS]
    deny: list[str] = _rules_for_directories(
        resolved_repo_root, PROTECTED_PATHS, FILE_WRITING_TOOLS
    )

    if role is Role.CODER:
        allow += _file_writing_rules(resolved_repo_root)
        allow.append(bash_rule_for_workbench(workbench_name))
        deny += _file_writing_rules(resolved_repo_root / ACCEPTANCE_TEST_DIRECTORY)
    elif role is Role.QA:
        allow += _file_writing_rules(resolved_repo_root / ACCEPTANCE_TEST_DIRECTORY)
        allow.append(bash_rule_for_workbench(workbench_name))
    elif role is Role.REVIEWER:
        deny += _file_writing_rules(resolved_repo_root)
    else:
        raise InvalidPolicyInput(f"no permission policy for role {role!r}")

    return {"permissions": {"allow": allow, "deny": deny}}


def write_permission_settings(settings: dict, destination: Path) -> Path:
    """Write `settings` as JSON to `destination` and return the path."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    return destination


def _file_writing_rules(directory: Path) -> list[str]:
    return [path_rule(tool, directory, is_directory=True) for tool in FILE_WRITING_TOOLS]


def _rules_for_directories(
    repo_root: Path, relative_paths: tuple[str, ...], tool_names: tuple[str, ...]
) -> list[str]:
    rules: list[str] = []
    for relative_path in relative_paths:
        target = repo_root / relative_path
        # A protected entry may be a file (CLAUDE.md) or a directory; deny both spellings so a
        # later-created directory of the same name is covered too.
        for tool_name in tool_names:
            rules.append(path_rule(tool_name, target, is_directory=False))
            rules.append(path_rule(tool_name, target, is_directory=True))
    return rules


def _require_confinable_repo(repo_root: Path) -> Path:
    if not repo_root.exists():
        raise InvalidPolicyInput(f"repo does not exist: {repo_root}")
    resolved = repo_root.resolve()
    if not resolved.is_dir():
        raise InvalidPolicyInput(f"repo is not a directory: {resolved}")
    if not (resolved / ".git").exists():
        raise InvalidPolicyInput(f"repo has no .git: {resolved}")
    return resolved


def _require_valid_workbench_name(workbench_name: str) -> None:
    if not WORKBENCH_NAME_PATTERN.fullmatch(workbench_name):
        raise InvalidPolicyInput(
            f"workbench name must match {WORKBENCH_NAME_PATTERN.pattern}: {workbench_name!r}"
        )
