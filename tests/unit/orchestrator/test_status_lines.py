import pytest

from aba.orchestrator.status_lines import (
    QaStatus,
    ReviewVerdict,
    StatusLineUnreadable,
    extract_decisions,
    parse_coder_status,
    parse_qa_status,
    parse_review_verdict,
)


def test_coder_ready():
    assert parse_coder_status("\n  STATUS: READY  \nDid the thing.").is_ready


def test_coder_needs_human():
    status = parse_coder_status("STATUS: NEEDS_HUMAN needs a Stripe API key\n")
    assert (status.is_ready, status.needs_human_reason) == (False, "needs a Stripe API key")


@pytest.mark.parametrize("line, verdict", [
    ("VERDICT: SHIP", ReviewVerdict.SHIP),
    ("VERDICT: SHIP WITH FIXES", ReviewVerdict.SHIP_WITH_FIXES),
    ("VERDICT: DO NOT SHIP", ReviewVerdict.DO_NOT_SHIP),
])
def test_review_verdicts(line, verdict):
    assert parse_review_verdict(line + "\n\nfindings") is verdict


def test_qa_statuses():
    assert parse_qa_status("QA: PASS") is QaStatus.PASS
    assert parse_qa_status("QA: FAIL\nS2 failed") is QaStatus.FAIL


def test_status_not_on_first_line_is_unreadable():
    with pytest.raises(StatusLineUnreadable):
        parse_coder_status("Here is my work.\nSTATUS: READY")


def test_later_quoted_status_is_ignored():
    assert parse_review_verdict("VERDICT: DO NOT SHIP\nThe format is VERDICT: SHIP") is ReviewVerdict.DO_NOT_SHIP


@pytest.mark.parametrize("text", ["**STATUS: READY**", "status: ready", "STATUS: READY.", "STATUS:READY"])
def test_bold_or_lowercase_is_unreadable(text):
    with pytest.raises(StatusLineUnreadable):
        parse_coder_status(text)


def test_needs_human_without_reason_is_unreadable():
    with pytest.raises(StatusLineUnreadable):
        parse_coder_status("STATUS: NEEDS_HUMAN ")


def test_empty_message_is_unreadable():
    with pytest.raises(StatusLineUnreadable):
        parse_qa_status("  \n\n")


def test_extract_decisions_stops_at_next_heading():
    text = "STATUS: READY\n## Decisions\n- Used SQLite for tests\n## Notes\nother"
    assert extract_decisions(text) == "- Used SQLite for tests"


def test_no_decisions_section_returns_none():
    assert extract_decisions("STATUS: READY\nnothing") is None


def test_empty_decisions_section_returns_none():
    assert extract_decisions("STATUS: READY\n## Decisions\n\n## Next\n") is None
