"""Docker mount arguments that keep protected paths read-only inside the workbench.

Agents may run any command through `docker exec` into the workbench, as root. Without these
read-only overlays that would bypass every Edit/Write deny rule: e.g. writing a git filter into
`.git/config`, which the driver's next host-side `git` call would execute on the Mac.

Read-only overlays can't protect a single file on a case-insensitive disk (writing `claude.md`
reaches `CLAUDE.md` through the writable repo mount), so file entries also rely on the integrity
check in `aba.verify.integrity`.
"""

from pathlib import Path

from aba.policy_gate.policy import ACCEPTANCE_TEST_DIRECTORY, PROTECTED_PATHS, InvalidPolicyInput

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
