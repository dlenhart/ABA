from pathlib import Path

import pytest

from aba.verify.junit_reports import ReportUnreadable, parse_junit

FIXTURES = Path(__file__).parents[2] / "fixtures" / "junit"


def parse(name):
    return parse_junit((FIXTURES / name).read_text())


def test_pytest_report():
    report = parse("pytest.xml")
    assert (len(report.cases), report.ran, report.failed) == (3, 2, 1)


def test_vitest_report():
    report = parse("vitest.xml")
    assert (report.ran, report.failed) == (2, 0)
    assert "recipes > adds a recipe" in report.cases[0].name


def test_go_report():
    report = parse("go.xml")
    assert (report.ran, report.failed) == (2, 1)


def test_playwright_report_keeps_scenario_tags():
    report = parse("playwright.xml")
    assert (report.ran, report.failed) == (2, 0)
    assert any("[S1]" in case.name for case in report.cases)


def test_all_skipped_runs_nothing():
    assert parse("all_skipped.xml").ran == 0


def test_empty_suite_is_unreadable():
    with pytest.raises(ReportUnreadable):
        parse("empty.xml")


def test_malformed_is_unreadable():
    with pytest.raises(ReportUnreadable):
        parse("malformed.xml")


def test_doctype_is_rejected():
    with pytest.raises(ReportUnreadable):
        parse_junit('<!DOCTYPE x [<!ENTITY a "aaaa">]><testsuites><testcase name="&a;"/></testsuites>')
