"""Read-only environment and GitHub permission preflight."""

from __future__ import annotations

import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from rich import box
from rich.console import Console
from rich.table import Table

from .analyzers.base import run_subprocess, scrubbed_env
from .analyzers.claude_runner import CLAUDE_READ_ONLY_TOOLS, build_claude_command
from .analyzers.codex_runner import build_codex_command
from .github.auth import PATAuth
from .github.client import GitHubClient, GitHubError
from .labels import all_labels
from .projects import LoadedProject, load_all_projects
from .settings import Settings
from .workspace.cloner import _git_auth_env

Status = Literal["ok", "warn", "fail", "skip"]


@dataclass(frozen=True)
class DoctorCheck:
    project: str
    check: str
    status: Status
    detail: str


@dataclass
class DoctorReport:
    checks: list[DoctorCheck] = field(default_factory=list)

    @property
    def has_failures(self) -> bool:
        return any(check.status == "fail" for check in self.checks)

    @property
    def exit_code(self) -> int:
        return 1 if self.has_failures else 0

    def add(self, project: str, check: str, status: Status, detail: str) -> None:
        self.checks.append(DoctorCheck(project, check, status, detail))


async def run_auth_doctor(settings: Settings, *, check_clis: bool = True) -> DoctorReport:
    """Run read-only preflight checks for every enabled project."""

    report = DoctorReport()
    try:
        global_cfg = settings.load_global_config()
        report.add("global", "config", "ok", f"loaded; dry_run={global_cfg.dry_run}")
    except Exception as exc:
        report.add("global", "config", "fail", str(exc))
        return report

    projects = _load_projects(report, settings)
    if check_clis:
        await _check_agent_clis(report)

    if not settings.github_token:
        report.add("global", "GITHUB_TOKEN", "fail", "empty or missing")
        return report
    report.add("global", "GITHUB_TOKEN", "ok", "present")

    if not projects:
        report.add("global", "projects", "warn", "no enabled projects found")
        return report

    async with GitHubClient(PATAuth(settings.github_token)) as gh:
        for project in projects:
            await _check_project(report, settings, gh, project)

    _add_read_only_write_notes(report)
    return report


def run_security_doctor(settings: Settings) -> DoctorReport:
    """Run local checks for analyzer hardening and bot-home MCP/plugin leakage."""

    report = DoctorReport()
    _check_runner_hardening(report)
    _check_bot_home_security(report, settings.data_dir / "bot-home")
    return report


def render_doctor_report(
    report: DoctorReport,
    console: Console | None = None,
    *,
    title: str = "GitHub Review Mate doctor",
) -> None:
    console = console or Console()
    table = Table(
        title=title,
        box=box.SIMPLE_HEAVY,
        expand=True,
        show_lines=False,
    )
    table.add_column("Status", width=8)
    table.add_column("Project", overflow="fold")
    table.add_column("Check", overflow="fold")
    table.add_column("Detail", overflow="fold")

    styles = {
        "ok": "green",
        "warn": "yellow",
        "fail": "red",
        "skip": "dim",
    }
    labels = {
        "ok": "OK",
        "warn": "WARN",
        "fail": "FAIL",
        "skip": "SKIP",
    }
    for check in report.checks:
        table.add_row(
            f"[{styles[check.status]}]{labels[check.status]}[/]",
            check.project,
            check.check,
            check.detail,
        )
    console.print(table)


def _load_projects(report: DoctorReport, settings: Settings) -> list[LoadedProject]:
    try:
        projects = load_all_projects(settings.projects_dir)
    except Exception as exc:
        report.add("global", "projects", "fail", str(exc))
        return []
    report.add(
        "global",
        "projects",
        "ok" if projects else "warn",
        f"{len(projects)} enabled project(s)",
    )
    return projects


def _check_runner_hardening(report: DoctorReport) -> None:
    claude_cmd = build_claude_command(max_turns=3)
    _require_absent(
        report,
        "claude runner",
        claude_cmd,
        ["--permission-mode", "bypassPermissions", "--dangerously-skip-permissions"],
    )
    _require_present(
        report,
        "claude runner",
        claude_cmd,
        [
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-chrome",
            "--no-session-persistence",
            "--setting-sources",
            "--tools",
        ],
    )
    if "--setting-sources" in claude_cmd:
        source = claude_cmd[claude_cmd.index("--setting-sources") + 1]
        report.add(
            "global",
            "claude setting sources",
            "ok" if source == "user" else "fail",
            source,
        )
    if "--tools" in claude_cmd:
        tools = claude_cmd[claude_cmd.index("--tools") + 1]
        report.add(
            "global",
            "claude tools",
            "ok" if tools == CLAUDE_READ_ONLY_TOOLS else "fail",
            tools,
        )

    codex_cmd = build_codex_command(prompt="test", workdir=Path("/tmp"))
    _require_present(
        report,
        "codex runner",
        codex_cmd,
        [
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "--sandbox",
            "read-only",
            "-c",
            "project_doc_max_bytes=0",
        ],
    )
    disabled = {
        codex_cmd[index + 1]
        for index, token in enumerate(codex_cmd[:-1])
        if token == "--disable"
    }
    required_disabled = {
        "apps",
        "enable_mcp_apps",
        "browser_use",
        "browser_use_external",
        "plugins",
        "multi_agent",
        "computer_use",
        "image_generation",
        "tool_search",
        "hooks",
    }
    missing_disabled = sorted(required_disabled - disabled)
    report.add(
        "global",
        "codex disabled features",
        "fail" if missing_disabled else "ok",
        f"missing: {', '.join(missing_disabled)}" if missing_disabled else "MCP/apps/plugins/browser disabled",
    )
    _require_absent(
        report,
        "codex runner",
        codex_cmd,
        ["--dangerously-bypass-approvals-and-sandbox"],
    )


def _check_bot_home_security(report: DoctorReport, bot_home: Path) -> None:
    if not bot_home.exists():
        report.add("bot-home", "path", "warn", f"{bot_home} does not exist yet")
        return
    report.add("bot-home", "path", "ok", str(bot_home))

    forbidden = [
        bot_home / ".claude" / "settings.json",
        bot_home / ".claude" / "settings.local.json",
        bot_home / ".codex" / "config.toml",
    ]
    for path in forbidden:
        exists = path.exists()
        report.add(
            "bot-home",
            path.relative_to(bot_home).as_posix(),
            "fail" if exists else "ok",
            "must not exist" if exists else "absent",
        )

    suspicious_files = sorted(
        p for p in bot_home.rglob("*") if p.is_file() and _is_mcp_or_plugin_file(p)
    )
    if suspicious_files:
        detail = ", ".join(p.relative_to(bot_home).as_posix() for p in suspicious_files[:8])
        if len(suspicious_files) > 8:
            detail += f", +{len(suspicious_files) - 8} more"
        report.add(
            "bot-home",
            "MCP/plugin artifacts",
            "warn",
            f"present but ignored by hardened runner flags: {detail}",
        )
    else:
        report.add("bot-home", "MCP/plugin artifacts", "ok", "none found")


def _is_mcp_or_plugin_file(path: Path) -> bool:
    lowered = path.as_posix().lower()
    name = path.name.lower()
    return (
        "mcp" in name
        or "/plugins/" in lowered
        or lowered.endswith("/plugins.sha")
        or "/codex_apps_tools/" in lowered
    )


def _require_present(
    report: DoctorReport,
    check: str,
    cmd: list[str],
    tokens: list[str],
) -> None:
    missing = [token for token in tokens if token not in cmd]
    report.add(
        "global",
        check,
        "fail" if missing else "ok",
        f"missing: {', '.join(missing)}" if missing else "required hardening flags present",
    )


def _require_absent(
    report: DoctorReport,
    check: str,
    cmd: list[str],
    tokens: list[str],
) -> None:
    present = [token for token in tokens if token in cmd]
    report.add(
        "global",
        check,
        "fail" if present else "ok",
        f"forbidden: {', '.join(present)}" if present else "forbidden flags absent",
    )


async def _check_agent_clis(report: DoctorReport) -> None:
    await _check_cli(
        report,
        "claude",
        build_claude_command(max_turns=3),
        stdin_input="say only the word OK",
    )
    await _check_cli(
        report,
        "codex",
        build_codex_command(prompt="say only the word OK", workdir=Path.cwd()),
    )


async def _check_cli(
    report: DoctorReport,
    binary: str,
    cmd: list[str],
    *,
    stdin_input: str | None = None,
) -> None:
    if shutil.which(binary) is None:
        report.add("global", f"{binary} CLI", "fail", f"{binary!r} is not on PATH")
        return
    try:
        rc, stdout, stderr = await run_subprocess(
            cmd,
            Path.cwd(),
            timeout_s=120,
            env=scrubbed_env(),
            stdin_input=stdin_input,
        )
    except Exception as exc:
        report.add("global", f"{binary} CLI", "fail", str(exc))
        return
    output = (stdout or stderr).strip()
    detail = _short(output) or "completed"
    if rc == 0:
        report.add("global", f"{binary} CLI", "ok", detail)
    else:
        report.add(
            "global",
            f"{binary} CLI",
            "fail",
            f"exit {rc}: {_short(stderr or stdout)}",
        )


async def _check_project(
    report: DoctorReport,
    settings: Settings,
    gh: GitHubClient,
    project: LoadedProject,
) -> None:
    cfg = project.config
    owner = cfg.owner
    repo_name = cfg.repo_name
    project_name = cfg.name

    repo = await _api_check(
        report,
        project_name,
        "repo read",
        lambda: gh.get_repo(owner, repo_name),
        ok_detail=f"{cfg.repo_full_name}",
    )
    await _check_git_access(report, settings, project)
    if repo is None:
        report.add(project_name, "sample endpoints", "skip", "repo metadata unavailable")
        return

    labels = await _api_check(
        report,
        project_name,
        "labels read",
        lambda: gh.list_repo_labels(owner, repo_name),
    )
    if labels is not None:
        expected = {spec.name for spec in all_labels(cfg.labels_prefix)}
        existing = {label.name for label in labels}
        missing = sorted(expected - existing)
        if missing:
            report.add(
                project_name,
                "bot labels",
                "warn",
                f"{len(missing)} missing; normal runs will try to create them",
            )
        else:
            report.add(project_name, "bot labels", "ok", "all canonical labels present")

    prs = await _api_check(
        report,
        project_name,
        "open PRs read",
        lambda: gh.list_open_prs(owner, repo_name),
    )
    issues = await _api_check(
        report,
        project_name,
        "open issues read",
        lambda: gh.list_open_issues(owner, repo_name),
    )
    await _api_check(
        report,
        project_name,
        "CODEOWNERS read",
        lambda: gh.get_codeowners(owner, repo_name),
        ok_detail="readable or absent",
    )
    await _api_check(
        report,
        project_name,
        "workflow runs read",
        lambda: gh.list_workflow_runs(owner, repo_name, limit=1),
    )

    if prs:
        pr = prs[0]
        await _api_check(
            report,
            project_name,
            "sample PR detail",
            lambda: gh.get_pr(owner, repo_name, pr.number),
            ok_detail=f"PR #{pr.number}",
        )
        await _api_check(
            report,
            project_name,
            "sample PR diff",
            lambda: gh.get_pr_diff(owner, repo_name, pr.number),
            ok_detail=f"PR #{pr.number}",
        )
        await _api_check(
            report,
            project_name,
            "sample PR files",
            lambda: gh.get_pr_files(owner, repo_name, pr.number),
            ok_detail=f"PR #{pr.number}",
        )
        await _api_check(
            report,
            project_name,
            "sample PR reviews",
            lambda: gh.list_pr_reviews(owner, repo_name, pr.number),
            ok_detail=f"PR #{pr.number}",
        )
        await _api_check(
            report,
            project_name,
            "sample PR review comments",
            lambda: gh.list_pr_review_comments(owner, repo_name, pr.number),
            ok_detail=f"PR #{pr.number}",
        )
        await _api_check(
            report,
            project_name,
            "sample PR issue comments",
            lambda: gh.list_issue_comments(owner, repo_name, pr.number),
            ok_detail=f"PR #{pr.number}",
        )
        await _api_check(
            report,
            project_name,
            "sample check runs",
            lambda: gh.list_check_runs(owner, repo_name, pr.head.sha),
            ok_detail=f"PR #{pr.number}",
        )
        await _api_check(
            report,
            project_name,
            "sample PR workflow runs",
            lambda: gh.list_workflow_runs_for_sha(owner, repo_name, pr.head.sha),
            ok_detail=f"PR #{pr.number}",
        )
    else:
        report.add(project_name, "sample PR endpoints", "skip", "no open PRs")

    if issues:
        issue = issues[0]
        await _api_check(
            report,
            project_name,
            "sample issue comments",
            lambda: gh.list_issue_comments(owner, repo_name, issue.number),
            ok_detail=f"issue #{issue.number}",
        )
    else:
        report.add(project_name, "sample issue endpoints", "skip", "no open issues")


async def _check_git_access(
    report: DoctorReport,
    settings: Settings,
    project: LoadedProject,
) -> None:
    try:
        rc, stdout, stderr = await run_subprocess(
            [
                "git",
                "ls-remote",
                "--heads",
                project.config.clone_url,
                project.config.default_branch,
            ],
            Path.cwd(),
            timeout_s=120,
            env=_git_auth_env(settings.github_token),
        )
    except Exception as exc:
        report.add(project.config.name, "git clone auth", "fail", str(exc))
        return
    if rc != 0:
        report.add(
            project.config.name,
            "git clone auth",
            "fail",
            f"exit {rc}: {_short(stderr or stdout)}",
        )
        return
    if not stdout.strip():
        report.add(
            project.config.name,
            "git clone auth",
            "warn",
            f"repo readable, but branch {project.config.default_branch!r} was not found",
        )
        return
    report.add(project.config.name, "git clone auth", "ok", "HTTPS git access works")


async def _api_check[T](
    report: DoctorReport,
    project: str,
    check: str,
    func: Callable[[], Awaitable[T]],
    *,
    ok_detail: str | None = None,
) -> T | None:
    try:
        value = await func()
    except GitHubError as exc:
        report.add(project, check, "fail", _github_error_detail(exc))
        return None
    except Exception as exc:
        report.add(project, check, "fail", str(exc))
        return None
    report.add(project, check, "ok", ok_detail or _value_detail(value))
    return value


def _add_read_only_write_notes(report: DoctorReport) -> None:
    report.add(
        "write permissions",
        "Issues: write",
        "skip",
        "read-only doctor did not post comments or labels",
    )
    report.add(
        "write permissions",
        "Pull requests: write",
        "skip",
        "read-only doctor did not create PR reviews",
    )
    report.add(
        "write permissions",
        "Actions: write",
        "skip",
        "read-only doctor did not dispatch or approve workflow runs",
    )
    report.add(
        "write permissions",
        "Contents: write",
        "skip",
        "read-only doctor did not merge a PR",
    )


def _github_error_detail(exc: GitHubError) -> str:
    return f"GitHub API {exc.status}: {_short(str(exc))}"


def _value_detail(value: object) -> str:
    if isinstance(value, list):
        return f"{len(value)} item(s)"
    if value is None:
        return "ok"
    return "ok"


def _short(value: str, limit: int = 180) -> str:
    compact = " ".join((value or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"
