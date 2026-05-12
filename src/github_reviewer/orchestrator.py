"""Top-level run loop. Fans out across projects + items with bounded concurrency."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Literal

from .analyzers.base import Analyzer
from .analyzers.claude_runner import ClaudeAnalyzer
from .analyzers.codex_runner import CodexAnalyzer
from .budget import Budget
from .github.auth import PATAuth
from .github.client import GitHubClient
from .labels import sync_labels
from .projects import LoadedProject, load_all_projects
from .settings import GlobalConfig, Settings
from .state.db import init_db
from .state.repository import Repository
from .ui.control import RunControl
from .ui.display import select_display
from .ui.events import (
    BudgetUpdated,
    EventBus,
    LogLine,
    ProjectFinished,
    ProjectStarted,
    RunFinished,
    RunStarted,
    RunState,
    WatchSleepFinished,
    WatchSleepStarted,
    WatchSleepTick,
)
from .workers.context import WorkerContext
from .workers.issue_worker import process_issue
from .workers.pr_worker import process_pr
from .workspace.cloner import Cloner

logger = logging.getLogger(__name__)

Mode = Literal["full", "fasttick", "once", "watch"]

WATCH_INTERVAL_DEFAULT_S = 3600


@dataclass
class _RunCtx:
    """Resources prepared once and reused across one or more ticks."""

    settings: Settings
    state: RunState
    bus: EventBus
    display: object  # Display protocol from ui.display
    repo: Repository
    projects: list[LoadedProject]
    auth: PATAuth
    project_sem: asyncio.Semaphore
    global_cfg: GlobalConfig
    run_control: RunControl


async def _setup(settings: Settings, bus: EventBus | None) -> _RunCtx | None:
    """Prepare DB / state / bus / display / projects / auth / semaphore.

    Returns None if no enabled projects are configured.
    """

    global_cfg = settings.load_global_config()
    await init_db(settings.db_path())
    repo = Repository(settings.db_path())

    state = RunState()
    if bus is None:
        bus = EventBus()
    bus.subscribe(state)

    # Logging is set up by CLI before this is called so log lines go to the bus too.
    run_control = RunControl()
    display = select_display(state, run_control=run_control)
    bus.subscribe(display)

    projects = load_all_projects(settings.projects_dir)
    if not projects:
        logger.warning("No enabled projects in %s", settings.projects_dir)
        return None

    auth = PATAuth(settings.github_token)
    project_sem = asyncio.Semaphore(global_cfg.concurrency.max_parallel_projects)
    return _RunCtx(
        settings=settings,
        state=state,
        bus=bus,
        display=display,
        repo=repo,
        projects=projects,
        auth=auth,
        project_sem=project_sem,
        global_cfg=global_cfg,
        run_control=run_control,
    )


async def _run_one_tick(rctx: _RunCtx, mode: Mode) -> None:
    """Execute a single full tick. Caller owns the display context."""

    # Reclaim any locks left over by a previous process that was killed
    # mid-analysis (Ctrl+C, OOM, container restart). Safe because ticks are
    # sequential — there's no live worker holding `state='running'` at the
    # moment a new tick begins.
    reclaimed = await rctx.repo.reclaim_orphan_locks()
    if reclaimed:
        await rctx.bus.emit(
            LogLine(
                level="WARNING",
                message=f"reclaimed {reclaimed} orphan lock(s) from a prior run",
            )
        )

    daily_used = await rctx.repo.tokens_used_today()
    budget = Budget(
        per_tick_api_calls=rctx.global_cfg.budget.per_tick_max_api_calls,
        per_tick_tokens=rctx.global_cfg.budget.per_tick_max_tokens,
        daily_tokens_used_at_start=daily_used,
        daily_tokens_max=rctx.global_cfg.budget.per_day_max_tokens,
    )
    started = time.time()
    run_id = await rctx.repo.start_run(mode)

    await rctx.bus.emit(RunStarted(mode=mode, started_at=started))

    async with GitHubClient(
        rctx.auth, on_call=lambda: budget.add_api_call(1)
    ) as gh:

        async def project_task(loaded: LoadedProject) -> None:
            async with rctx.project_sem:
                if budget.is_tripped:
                    return
                await _process_project(
                    settings=rctx.settings,
                    repo=rctx.repo,
                    gh=gh,
                    loaded=loaded,
                    bus=rctx.bus,
                    run_id=run_id,
                    budget=budget,
                    global_cfg_max_items=rctx.global_cfg.concurrency.max_parallel_items_per_project,
                    dry_run=rctx.global_cfg.dry_run,
                    bot_login=rctx.settings.github_bot_login,
                    mode=mode,
                )

        await asyncio.gather(*(project_task(p) for p in rctx.projects))

    snap = budget.snapshot()
    await rctx.repo.finish_run(
        run_id,
        items_processed=rctx.state.items_processed,
        errors=rctx.state.errors,
        budget_tokens=snap.tokens_used,
        budget_api_calls=snap.api_calls_used,
    )
    await rctx.repo.add_budget_event(run_id, "tokens", snap.tokens_used)
    await rctx.bus.emit(BudgetUpdated(
        api_used=snap.api_calls_used, api_max=snap.api_calls_max,
        tokens_used=snap.tokens_used, tokens_max=snap.tokens_max,
    ))
    duration = time.time() - started
    await rctx.bus.emit(
        RunFinished(
            items_processed=rctx.state.items_processed,
            errors=rctx.state.errors,
            duration_s=duration,
        )
    )


async def run(
    settings: Settings,
    *,
    mode: Mode = "full",
    bus: EventBus | None = None,
) -> int:
    """One-shot entrypoint. Returns process exit code.

    `bus` is optional so callers (e.g. CLI) can register handlers — like the
    log-forwarder in setup_logging — *before* the run starts. Otherwise log
    lines emitted via stdlib logging would land on a different bus instance
    than the one the live UI subscribes to, and the log panel stays empty.
    """

    rctx = await _setup(settings, bus)
    if rctx is None:
        return 0
    try:
        async with rctx.display:
            await _run_one_tick(rctx, mode)
    except asyncio.CancelledError:
        return 130
    return 1 if rctx.state.errors else 0


async def run_watch(
    settings: Settings,
    *,
    interval_s: int = WATCH_INTERVAL_DEFAULT_S,
    bus: EventBus | None = None,
) -> int:
    """Foreground forever-loop. Live UI persists across ticks; sleeps between.

    Exits cleanly on Ctrl+C / asyncio cancellation. Returns the last tick's
    error-aware exit code.
    """

    rctx = await _setup(settings, bus)
    if rctx is None:
        return 0

    rc = 0
    async with rctx.display:
        while True:
            try:
                await _run_one_tick(rctx, "watch")
            except asyncio.CancelledError:
                break
            rc = 1 if rctx.state.errors else 0
            await rctx.bus.emit(
                LogLine(level="INFO", message=f"next tick in {interval_s}s — Ctrl+C/q to stop")
            )
            try:
                await _sleep_until_next_tick(
                    rctx.bus,
                    interval_s,
                    run_control=rctx.run_control,
                )
            except asyncio.CancelledError:
                break
    return rc


async def _sleep_until_next_tick(
    bus: EventBus,
    interval_s: int,
    *,
    run_control: RunControl | None = None,
) -> None:
    next_run_at = time.time() + interval_s
    await bus.emit(WatchSleepStarted(next_run_at=next_run_at, interval_s=interval_s))
    try:
        if run_control is not None and run_control.consume_run_now():
            await bus.emit(LogLine(level="INFO", message="run requested now"))
            return
        while True:
            now = time.time()
            remaining = next_run_at - now
            if remaining <= 0:
                break
            await bus.emit(WatchSleepTick(now=now))
            sleep_s = min(1.0, remaining)
            if run_control is None:
                await asyncio.sleep(sleep_s)
                continue
            try:
                await asyncio.wait_for(run_control.event.wait(), timeout=sleep_s)
            except TimeoutError:
                continue
            if run_control.consume_run_now():
                await bus.emit(LogLine(level="INFO", message="run requested now"))
                return
    finally:
        await bus.emit(WatchSleepFinished())


async def _process_project(
    *,
    settings: Settings,
    repo: Repository,
    gh: GitHubClient,
    loaded: LoadedProject,
    bus: EventBus,
    run_id: int,
    budget: Budget,
    global_cfg_max_items: int,
    dry_run: bool,
    bot_login: str,
    mode: Mode,
) -> None:
    project_name = loaded.config.name
    owner, repo_name = loaded.config.owner, loaded.config.repo_name

    if mode == "fasttick":
        # Re-poll items previously left in awaiting_tests / tests_failed only.
        prs_meta = await repo.items_in_states(
            project_name, "pr", ["awaiting_tests", "tests_failed"]
        )
        prs = []
        for r in prs_meta:
            try:
                pr = await gh.get_pr(owner, repo_name, r.item_number)
                if pr.state == "open":
                    prs.append(pr)
                else:
                    await repo.mark_item_closed(
                        project_name,
                        "pr",
                        r.item_number,
                        last_action="closed on GitHub during fasttick",
                    )
            except Exception:
                continue
        issues = []
    else:
        prs = await gh.list_open_prs(owner, repo_name)
        issues = await gh.list_open_issues(owner, repo_name)
        closed_prs = await repo.mark_items_not_open(
            project_name,
            "pr",
            {pr.number for pr in prs},
        )
        closed_issues = await repo.mark_items_not_open(
            project_name,
            "issue",
            {issue.number for issue in issues},
        )
        if closed_prs or closed_issues:
            await bus.emit(
                LogLine(
                    level="INFO",
                    message=(
                        f"[{project_name}] marked closed items "
                        f"(prs={closed_prs}, issues={closed_issues})"
                    ),
                )
            )

    await bus.emit(
        ProjectStarted(name=project_name, prs_total=len(prs), issues_total=len(issues))
    )

    try:
        labels_created, labels_updated = await sync_labels(
            gh,
            owner,
            repo_name,
            prefix=loaded.config.labels_prefix,
        )
        if labels_created or labels_updated:
            await bus.emit(
                LogLine(
                    level="INFO",
                    message=(
                        f"[{project_name}] labels synced "
                        f"(created={labels_created}, updated={labels_updated})"
                    ),
                )
            )
    except Exception as exc:
        logger.warning("label sync failed for %s: %s", project_name, exc)
        await bus.emit(
            LogLine(
                level="WARNING",
                message=(
                    f"[{project_name}] label sync failed; "
                    "comments/reviews may still work, labels may not: "
                    f"{exc}"
                ),
            )
        )

    cloner = Cloner(settings.worktrees_dir(), settings.reference_repos_dir())
    await bus.emit(
        LogLine(
            level="INFO",
            message=f"[{project_name}] preparing reference clone",
        )
    )
    try:
        reference_repo_path = await cloner.ensure_reference_repo(
            repo_full=loaded.config.repo_full_name,
            clone_url=loaded.config.clone_url,
            default_branch=loaded.config.default_branch,
            github_token=settings.github_token,
        )
    except Exception as exc:
        logger.warning("reference repo setup failed for %s: %s", project_name, exc)
        await bus.emit(
            LogLine(
                level="WARNING",
                message=f"[{project_name}] reference repo setup failed: {exc}",
            )
        )
        await bus.emit(ProjectFinished(name=project_name))
        return
    await bus.emit(
        LogLine(
            level="INFO",
            message=f"[{project_name}] reference clone ready",
        )
    )

    analyzers: list[Analyzer] = []
    codex_spec = loaded.config.analyzer.codex
    claude_spec = loaded.config.analyzer.claude
    if codex_spec.enabled:
        analyzers.append(
            CodexAnalyzer(
                model=codex_spec.model,
                reasoning_effort=codex_spec.reasoning_effort,
            )
        )
    if claude_spec.enabled:
        analyzers.append(
            ClaudeAnalyzer(
                model=claude_spec.model,
                effort=claude_spec.effort,
                fallback_model=claude_spec.fallback_model,
            )
        )

    ctx = WorkerContext(
        settings=settings,
        repo=repo,
        gh=gh,
        cloner=cloner,
        reference_repo_path=reference_repo_path,
        project=loaded,
        analyzers=analyzers,
        bot_login=bot_login,
        dry_run=dry_run,
        run_id=run_id,
        budget=budget,
        bus=bus,
    )

    item_sem = asyncio.Semaphore(global_cfg_max_items)

    async def pr_task(pr) -> None:
        async with item_sem:
            if budget.is_tripped:
                return
            await process_pr(ctx, pr)

    async def issue_task(issue) -> None:
        async with item_sem:
            if budget.is_tripped:
                return
            await process_issue(ctx, issue)

    tasks: list = []
    for pr in prs:
        tasks.append(pr_task(pr))
    for issue in issues:
        tasks.append(issue_task(issue))

    if tasks:
        await asyncio.gather(*tasks)

    await bus.emit(ProjectFinished(name=project_name))
