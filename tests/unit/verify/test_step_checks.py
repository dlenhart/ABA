import pytest

from aba.policy_gate.roles import Role
from aba.verify.integrity_guard import IntegrityViolation
from aba.verify.step_checks import check_step_changes


def test_coder_changing_source_passes():
    check_step_changes(Role.CODER, "I1", [], ["src/app.py", "package.json"])


def test_coder_touching_acceptance_tests_raises():
    with pytest.raises(IntegrityViolation):
        check_step_changes(Role.CODER, "I1", ["tests/acceptance"], ["tests/acceptance/I1/x.spec.ts"])


def test_qa_writing_own_item_tests_passes():
    check_step_changes(Role.QA, "I1", ["tests/acceptance"], ["tests/acceptance/I1/add.spec.ts"])


def test_qa_writing_other_item_tests_raises():
    with pytest.raises(IntegrityViolation):
        check_step_changes(Role.QA, "I1", ["tests/acceptance"], ["tests/acceptance/I2/x.spec.ts"])


def test_qa_touching_source_raises():
    with pytest.raises(IntegrityViolation):
        check_step_changes(Role.QA, "I1", [], ["src/app.py"])


def test_qa_touching_other_protected_target_raises():
    with pytest.raises(IntegrityViolation):
        check_step_changes(Role.QA, "I1", ["tests/acceptance", "aba"], ["tests/acceptance/I1/x"])


def test_reviewer_with_any_change_raises():
    with pytest.raises(IntegrityViolation):
        check_step_changes(Role.REVIEWER, "I1", [], ["notes.md"])


def test_reviewer_with_no_change_passes():
    check_step_changes(Role.REVIEWER, "I1", [], [])
