"""Global runtime settings (env + config/config.yaml)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConcurrencyConfig(BaseModel):
    max_parallel_projects: int = 4
    max_parallel_items_per_project: int = 8
    item_lock_stale_after_s: int = 1800


class BudgetConfig(BaseModel):
    per_tick_max_api_calls: int = 2000
    per_tick_max_tokens: int = 5_000_000
    per_day_max_tokens: int = 50_000_000


class CronConfig(BaseModel):
    full_schedule: str = "0 * * * *"
    fasttick_schedule: str = "*/5 * * * *"
    awaiting_tests_max_age_h: int = 24


class GlobalConfig(BaseModel):
    dry_run: bool = True
    concurrency: ConcurrencyConfig = ConcurrencyConfig()
    budget: BudgetConfig = BudgetConfig()
    cron: CronConfig = CronConfig()


class Settings(BaseSettings):
    """Process-level settings. YAML config is loaded into `global_config`."""

    model_config = SettingsConfigDict(
        env_prefix="GH_REVIEWER_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    config: Path = Field(default=Path("/app/config/config.yaml"))
    projects_dir: Path = Field(default=Path("/app/projects"))
    data_dir: Path = Field(default=Path("/app/data"))

    github_token: str = Field(default="", alias="GITHUB_TOKEN")
    github_bot_login: str = Field(default="", alias="GITHUB_BOT_LOGIN")

    # No LLM API keys: claude/codex CLIs authenticate via OAuth tokens located in
    # the bot's HOME directory, which is bind-mounted from `./data/bot-home/`.

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(
        default="INFO", alias="LOG_LEVEL"
    )

    dry_run_override: bool | None = None

    def db_path(self) -> Path:
        return self.data_dir / "reviewer.db"

    def worktrees_dir(self) -> Path:
        return self.data_dir / "worktrees"

    def reference_repos_dir(self) -> Path:
        return self.data_dir / "reference-repos"

    def load_global_config(self) -> GlobalConfig:
        if not self.config.exists():
            return GlobalConfig()
        raw = yaml.safe_load(self.config.read_text(encoding="utf-8")) or {}
        cfg = GlobalConfig.model_validate(raw)
        if self.dry_run_override is not None:
            cfg.dry_run = self.dry_run_override
        return cfg


def get_settings() -> Settings:
    return Settings()
