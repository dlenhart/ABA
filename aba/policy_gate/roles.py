from enum import StrEnum


class Role(StrEnum):
    """An agent role in the code, review, QA loop."""

    CODER = "coder"
    REVIEWER = "reviewer"
    QA = "qa"
