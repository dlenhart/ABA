"""Parses the status line each role must put on the first line of its final message.

Status lines only say "done" or "I need the human"; verification gates decide results.
"""

import re
from dataclasses import dataclass
from enum import StrEnum


class StatusLineUnreadable(ValueError):
    """Raised when the first non-empty line isn't exactly a valid status line."""


@dataclass(frozen=True)
class CoderStatus:
    is_ready: bool
    needs_human_reason: str | None


class ReviewVerdict(StrEnum):
    SHIP = "SHIP"
    SHIP_WITH_FIXES = "SHIP WITH FIXES"
    DO_NOT_SHIP = "DO NOT SHIP"


class QaStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"


_NEEDS_HUMAN = re.compile(r"^STATUS: NEEDS_HUMAN (\S.*)$")
_DECISIONS_HEADING = re.compile(r"^## Decisions\s*$", re.MULTILINE)
_NEXT_HEADING = re.compile(r"^## ", re.MULTILINE)


def first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    raise StatusLineUnreadable("final message is empty")


def parse_coder_status(text: str) -> CoderStatus:
    line = first_line(text)
    if line == "STATUS: READY":
        return CoderStatus(is_ready=True, needs_human_reason=None)
    match = _NEEDS_HUMAN.fullmatch(line)
    if match:
        return CoderStatus(is_ready=False, needs_human_reason=match.group(1).strip())
    raise StatusLineUnreadable(f"not a coder status line: {line!r}")


def parse_review_verdict(text: str) -> ReviewVerdict:
    line = first_line(text)
    for verdict in ReviewVerdict:
        if line == f"VERDICT: {verdict.value}":
            return verdict
    raise StatusLineUnreadable(f"not a review verdict line: {line!r}")


def parse_qa_status(text: str) -> QaStatus:
    line = first_line(text)
    for status in QaStatus:
        if line == f"QA: {status.value}":
            return status
    raise StatusLineUnreadable(f"not a QA status line: {line!r}")


def extract_decisions(text: str) -> str | None:
    """Body of the `## Decisions` section, up to the next `## ` heading, or None if absent."""
    heading = _DECISIONS_HEADING.search(text)
    if heading is None:
        return None
    rest = text[heading.end():]
    next_heading = _NEXT_HEADING.search(rest)
    body = rest[: next_heading.start()] if next_heading else rest
    return body.strip() or None
