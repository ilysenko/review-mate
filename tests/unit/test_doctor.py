from __future__ import annotations

from github_reviewer.doctor import DoctorReport, run_security_doctor
from github_reviewer.settings import Settings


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


def test_security_doctor_fails_on_active_config_files(tmp_path) -> None:
    bot_home = tmp_path / "bot-home"
    (bot_home / ".claude").mkdir(parents=True)
    (bot_home / ".codex").mkdir(parents=True)
    (bot_home / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
    (bot_home / ".codex" / "config.toml").write_text("", encoding="utf-8")

    report = run_security_doctor(Settings(data_dir=tmp_path))

    assert report.has_failures is True
    failed = {(check.project, check.check) for check in report.checks if check.status == "fail"}
    assert ("bot-home", ".claude/settings.json") in failed
    assert ("bot-home", ".codex/config.toml") in failed


def test_security_doctor_warns_on_cached_mcp_artifacts(tmp_path) -> None:
    bot_home = tmp_path / "bot-home"
    plugin_file = bot_home / ".claude" / "plugins" / "installed_plugins.json"
    plugin_file.parent.mkdir(parents=True)
    plugin_file.write_text("{}", encoding="utf-8")

    report = run_security_doctor(Settings(data_dir=tmp_path))

    assert report.has_failures is False
    warnings = [check for check in report.checks if check.status == "warn"]
    assert any(check.check == "MCP/plugin artifacts" for check in warnings)


def test_security_doctor_checks_runner_hardening(tmp_path) -> None:
    report = run_security_doctor(Settings(data_dir=tmp_path))

    assert report.has_failures is False
    checks = {(check.project, check.check): check for check in report.checks}
    assert checks[("global", "claude runner")].status == "ok"
    assert checks[("global", "claude tools")].status == "ok"
    assert checks[("global", "claude setting sources")].detail == "user"
    assert checks[("global", "codex runner")].status == "ok"
    assert checks[("global", "codex disabled features")].status == "ok"
