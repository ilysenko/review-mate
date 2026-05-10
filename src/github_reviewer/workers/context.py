"""Shared context passed to PR + Issue workers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..analyzers.base import Analyzer
from ..budget import Budget
from ..github.client import GitHubClient
from ..projects import LoadedProject
from ..settings import Settings
from ..state.repository import Repository
from ..ui.events import EventBus
from ..workspace.cloner import Cloner


@dataclass
class WorkerContext:
    settings: Settings
    repo: Repository
    gh: GitHubClient
    cloner: Cloner
    reference_repo_path: Path
    project: LoadedProject
    analyzers: list[Analyzer]
    bot_login: str
    dry_run: bool
    run_id: int
    budget: Budget
    bus: EventBus
