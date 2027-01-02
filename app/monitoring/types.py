"""
app/monitoring/types.py — the check contract shared by every monitor module.

A check is a small, honest observation: PASS, WARNING, FAIL or UNKNOWN, with
the value, where it came from and when it was measured.  UNKNOWN is a first
class result: a check that did not run (no data, timeout, error) must never be
reported as PASS.  Aggregation follows the same rule.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Iterable, List, Optional


class Status(str, Enum):
    PASS = "PASS"
    WARNING = "WARNING"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"

    @property
    def emoji(self) -> str:
        return {
            Status.PASS: "🟢",
            Status.WARNING: "🟡",
            Status.FAIL: "🔴",
            Status.UNKNOWN: "⚪",
        }[self]

    @property
    def label(self) -> str:
        return {
            Status.PASS: "работает",
            Status.WARNING: "есть предупреждения",
            Status.FAIL: "не работает",
            Status.UNKNOWN: "нет данных",
        }[self]


def overall_status(statuses: Iterable[Status]) -> Status:
    """
    Combine partial results.

    FAIL wins, then WARNING.  A mix of PASS and UNKNOWN is a WARNING: the
    report is not wrong, but it does not cover everything, and PASS must not
    be claimed for a check that never ran.
    """
    values: List[Status] = [Status(status) for status in statuses]
    if not values:
        return Status.UNKNOWN
    if Status.FAIL in values:
        return Status.FAIL
    measured = [status for status in values if status is not Status.UNKNOWN]
    if not measured:
        return Status.UNKNOWN
    if Status.WARNING in measured or len(measured) < len(values):
        return Status.WARNING
    return Status.PASS


@dataclass(frozen=True)
class CheckResult:
    key: str
    status: Status
    value: Optional[str] = None
    source: str = ""
    measured_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    detail: str = ""
    link: Optional[str] = None

    def with_detail(self, detail: str) -> "CheckResult":
        return CheckResult(
            key=self.key,
            status=self.status,
            value=self.value,
            source=self.source,
            measured_at=self.measured_at,
            detail=detail or self.detail,
            link=self.link,
        )


@dataclass
class Section:
    key: str
    title: str
    checks: List[CheckResult] = field(default_factory=list)

    @property
    def status(self) -> Status:
        return overall_status(check.status for check in self.checks)

    def find(self, key: str) -> Optional[CheckResult]:
        for check in self.checks:
            if check.key == key:
                return check
        return None


@dataclass
class Report:
    generated_at: datetime
    sections: List[Section] = field(default_factory=list)

    @property
    def status(self) -> Status:
        return overall_status(section.status for section in self.sections)

    @property
    def checks(self) -> List[CheckResult]:
        return [check for section in self.sections for check in section.checks]

    def find(self, key: str) -> Optional[CheckResult]:
        for check in self.checks:
            if check.key == key:
                return check
        return None

    def section(self, key: str) -> Optional[Section]:
        for section in self.sections:
            if section.key == key:
                return section
        return None
