from __future__ import annotations

from github_reviewer.doctor import DoctorReport


def test_doctor_report_exit_code_ignores_warnings_and_skips() -> None:
    report = DoctorReport()
    report.add("global", "config", "ok", "loaded")
    report.add("project", "labels", "warn", "missing labels")
    report.add("write permissions", "merge", "skip", "read-only")

    assert report.has_failures is False
    assert report.exit_code == 0


def test_doctor_report_exit_code_fails_on_failures() -> None:
    report = DoctorReport()
    report.add("project", "repo read", "fail", "403")

    assert report.has_failures is True
    assert report.exit_code == 1
