"""Reads JUnit XML, the one test-report format every supported toolchain can write."""

import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from typing import Literal


class ReportUnreadable(ValueError):
    """Raised for a report that is malformed, unsafe, or contains no test cases."""


@dataclass(frozen=True)
class TestCase:
    __test__ = False  # not a pytest test class

    name: str
    outcome: Literal["passed", "failed", "skipped"]
    location: str = ""  # the test's file (JUnit `file`, else `classname`)


@dataclass(frozen=True)
class TestReport:
    __test__ = False

    cases: tuple[TestCase, ...]

    @property
    def ran(self) -> int:
        return sum(1 for case in self.cases if case.outcome != "skipped")

    @property
    def failed(self) -> int:
        return sum(1 for case in self.cases if case.outcome == "failed")


def parse_junit(xml_text: str) -> TestReport:
    # The report comes from agent-written test code: refuse entity tricks outright.
    if "<!doctype" in xml_text.lower() or "<!entity" in xml_text.lower():
        raise ReportUnreadable("report contains a DOCTYPE or ENTITY declaration")
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as error:
        raise ReportUnreadable(f"report is not valid XML: {error}") from error
    cases = tuple(_read_case(element) for element in root.iter("testcase"))
    if not cases:
        raise ReportUnreadable("report contains no test cases")
    return TestReport(cases)


def _read_case(element: ElementTree.Element) -> TestCase:
    class_name = element.get("classname", "")
    name = element.get("name", "")
    full_name = f"{class_name} {name}".strip()
    location = element.get("file") or class_name
    if element.find("failure") is not None or element.find("error") is not None:
        return TestCase(full_name, "failed", location)
    if element.find("skipped") is not None:
        return TestCase(full_name, "skipped", location)
    return TestCase(full_name, "passed", location)
