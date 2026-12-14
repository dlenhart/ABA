"""Which files each role may change in one step. A second layer behind the policy gate."""

from aba.policy_gate.policy import ACCEPTANCE_TEST_DIRECTORY
from aba.policy_gate.roles import Role
from aba.verify.integrity_guard import IntegrityViolation


def check_step_changes(role: Role, item_id: str, changed: list[str], changed_files: list[str]) -> None:
    """Raise `IntegrityViolation` if this step changed anything its role may not.

    `changed` are integrity targets that changed; `changed_files` are repo paths git reports changed.
    """
    if role is Role.REVIEWER:
        if changed_files:
            raise IntegrityViolation(changed_files)
        return
    if role is Role.CODER:
        if changed:
            raise IntegrityViolation(changed)
        return
    if role is Role.QA:
        item_directory = f"{ACCEPTANCE_TEST_DIRECTORY}/{item_id}/"
        outside = [path for path in changed_files if not path.startswith(item_directory)]
        unexpected_targets = [path for path in changed if path != ACCEPTANCE_TEST_DIRECTORY]
        if outside or unexpected_targets:
            raise IntegrityViolation(unexpected_targets + outside)
        return
    raise ValueError(f"no step rules for role {role!r}")
