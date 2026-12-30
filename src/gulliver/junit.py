"""JUnit XML for lint findings and data checks."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

from .receipts import check_detail

# XML 1.0 forbids most control characters, even in escaped SQL literals.
_XML_BAD = {cp: "\ufffd" for cp in (*range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20), 0xFFFE, 0xFFFF)}


class Report:
    def __init__(self, name: str):
        self.root = ET.Element("testsuites", name=name)
        self.suites: dict[str, ET.Element] = {}

    def add(self, suite: str, name: str, detail: str = "", *, failure: str = "", error: str = "", message: str = "") -> None:
        if suite not in self.suites:
            self.suites[suite] = ET.SubElement(self.root, "testsuite", name=suite, skipped="0")
        case = ET.SubElement(self.suites[suite], "testcase", classname=suite, name=name)
        if failure or error:
            tag = "failure" if failure else "error"
            ET.SubElement(case, tag, type=failure or error, message=message or detail).text = detail
        elif detail:
            ET.SubElement(case, "system-out").text = detail

    def render(self) -> str:
        for node in [self.root, *self.suites.values()]:
            node.set("tests", str(len(node.findall(".//testcase"))))
            node.set("failures", str(len(node.findall(".//failure"))))
            node.set("errors", str(len(node.findall(".//error"))))
        ET.indent(self.root)
        xml = ET.tostring(self.root, encoding="unicode").translate(_XML_BAD)
        return '<?xml version="1.0" encoding="UTF-8"?>\n' + xml


def check_junit(result: dict[str, Any], target: str | None = None) -> str:
    report = Report("gulliver check")
    # A target that could not run may only have its table and name in the --all summary.
    for summary, run in zip(result.get("targets", [result]), result.get("results", [result]), strict=True):
        table = summary.get("target") or target or "gulliver check"
        prefix = f"{summary['name']}: " if summary.get("name") else ""
        if not run.get("checks"):
            detail = run.get("error") or run["next_step"]
            report.add(table, prefix + "gulliver check", detail, error=run["status"])
            continue
        for check in run["checks"]:
            name = prefix + check["check"]
            if check.get("column"):
                name += f" on {check['column']}"
            detail = check_detail(check)
            failed = check.get("passed") is False or check.get("status") == "fail"
            report.add(table, name, detail, failure=check["check"] if failed else "")
    return report.render()
