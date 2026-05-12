"""Click CLI: run / auth-doctor / status / ensure-labels."""

from __future__ import annotations

import asyncio
import logging
import sys

import click
from rich.console import Console
from rich.table import Table

from .doctor import render_doctor_report, run_auth_doctor, run_security_doctor
from .github.auth import PATAuth
from .github.client import GitHubClient
from .labels import sync_labels
from .logging_setup import setup_logging
from .orchestrator import (
    WATCH_INTERVAL_DEFAULT_S,
)
from .orchestrator import (
    run as run_orchestrator,
)
from .orchestrator import (
    run_watch as run_orchestrator_watch,
)
from .projects import load_all_projects
from .settings import get_settings
from .state.db import connect, init_db
from .ui.events import EventBus

logger = logging.getLogger(__name__)


@click.group()
@click.version_option(package_name="github-reviewer")
def main() -> None:
    """GitHub auto-reviewer for PRs + issues."""


@main.command()
@click.option(
    "--mode",
    type=click.Choice(["full", "fasttick", "once", "watch"], case_sensitive=False),
    default="full",
    help=(
        "full = standard hourly tick; fasttick = re-poll awaiting_tests; "
        "once = single interactive tick with the Textual TUI; "
        "watch = foreground forever-loop with the TUI (q or Ctrl+C to stop)"
    ),
)
@click.option(
    "--watch-interval",
    type=int,
    default=WATCH_INTERVAL_DEFAULT_S,
    show_default=True,
    help="Seconds to sleep between ticks in --mode=watch.",
)
@click.option(
    "--dry-run/--no-dry-run",
    default=None,
    help="Override dry_run from config.yaml",
)
def run(mode: str, watch_interval: int, dry_run: bool | None) -> None:
    """Execute one tick (full / fasttick / once) or loop forever (watch)."""

    settings = get_settings()
    if dry_run is not None:
        settings.dry_run_override = dry_run

    bus = EventBus()
    setup_logging(settings.log_level, bus)

    if mode == "watch":
        rc = asyncio.run(
            run_orchestrator_watch(settings, interval_s=watch_interval, bus=bus)
        )
    else:
        rc = asyncio.run(run_orchestrator(settings, mode=mode, bus=bus))
    sys.exit(rc)


@main.command("ensure-labels")
def ensure_labels_cmd() -> None:
    """Create canonical bot labels in every configured repo."""

    settings = get_settings()
    setup_logging(settings.log_level, bus=None)
    asyncio.run(_ensure_labels_async(settings))


async def _ensure_labels_async(settings) -> None:
    auth = PATAuth(settings.github_token)
    projects = load_all_projects(settings.projects_dir)
    async with GitHubClient(auth) as gh:
        for p in projects:
            click.echo(f"Ensuring labels in {p.config.repo_full_name} …")
            created, updated = await sync_labels(
                gh,
                p.config.owner,
                p.config.repo_name,
                prefix=p.config.labels_prefix,
            )
            click.echo(f"  created={created} updated={updated}")
    click.echo("Done.")


@main.command("auth-doctor")
@click.option(
    "--skip-clis",
    is_flag=True,
    help="Only check config, GitHub token, repositories, and GitHub read permissions.",
)
def auth_doctor(skip_clis: bool) -> None:
    """Verify CLI auth plus read-only GitHub access for every configured repo."""

    settings = get_settings()
    setup_logging(settings.log_level, bus=None)
    report = asyncio.run(run_auth_doctor(settings, check_clis=not skip_clis))
    render_doctor_report(report, title="GitHub Review Mate auth doctor")
    sys.exit(report.exit_code)


@main.command("security-doctor")
def security_doctor() -> None:
    """Verify analyzer hardening and local bot-home MCP/plugin isolation."""

    settings = get_settings()
    setup_logging(settings.log_level, bus=None)
    report = run_security_doctor(settings)
    render_doctor_report(report, title="GitHub Review Mate security doctor")
    sys.exit(report.exit_code)


@main.command()
def status() -> None:
    """Print a summary table of items in SQLite."""

    settings = get_settings()
    asyncio.run(_status_async(settings))


async def _status_async(settings) -> None:
    await init_db(settings.db_path())
    console = Console()
    async with connect(settings.db_path()) as db:
        cursor = await db.execute(
            """
            SELECT project, item_type, state, COUNT(*) AS n
            FROM items
            GROUP BY project, item_type, state
            ORDER BY project, item_type, state
            """
        )
        rows = await cursor.fetchall()

        recent_runs = await db.execute(
            """
            SELECT id, mode, started_at, finished_at, items_processed, errors
            FROM runs ORDER BY id DESC LIMIT 10
            """
        )
        runs = await recent_runs.fetchall()

    t = Table(title="Items by state")
    for col in ("project", "type", "state", "count"):
        t.add_column(col)
    for r in rows:
        t.add_row(r["project"], r["item_type"], r["state"], str(r["n"]))
    console.print(t)

    rt = Table(title="Recent runs")
    for col in ("id", "mode", "started", "finished", "items", "errors"):
        rt.add_column(col)
    for r in runs:
        rt.add_row(
            str(r["id"]),
            r["mode"],
            r["started_at"] or "",
            r["finished_at"] or "(running)",
            str(r["items_processed"]),
            str(r["errors"]),
        )
    console.print(rt)


if __name__ == "__main__":
    main()
