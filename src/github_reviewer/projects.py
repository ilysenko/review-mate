"""Per-project config loader: project.yaml + prompts/*.md."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field, field_validator


class ClaudeSpec(BaseModel):
    """Per-project overrides for the Claude Code agent (`claude --print`)."""

    enabled: bool = True
    model: str | None = None
    """`opus`, `sonnet`, or a full ID like `claude-opus-4-7` / `claude-sonnet-4-6`. None → CLI default."""
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    """Maps to `claude --effort <level>`. None → CLI default."""
    fallback_model: str | None = None
    """Maps to `claude --fallback-model <model>`. Used when the primary is overloaded."""
    timeout_s: int = 600


class CodexSpec(BaseModel):
    """Per-project overrides for the OpenAI Codex agent (`codex exec`)."""

    enabled: bool = True
    model: str | None = None
    """e.g. `gpt-5.5`, `gpt-5-codex`. None → CLI default."""
    reasoning_effort: Literal["minimal", "low", "medium", "high"] | None = None
    """Maps to `-c model_reasoning_effort=<level>`. None → CLI default."""
    timeout_s: int = 600


class CommentClassifierCodexSpec(BaseModel):
    """Cheap Codex CLI pass used only to classify new human comments."""

    model: str | None = "gpt-5.4-mini"
    reasoning_effort: Literal["minimal", "low", "medium", "high"] | None = "low"
    timeout_s: int = 60


class CommentClassifierClaudeSpec(BaseModel):
    """Fallback Claude Code CLI pass for comment classification."""

    model: str | None = "claude-sonnet-4-6"
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = "low"
    timeout_s: int = 60


class CommentClassifierConfig(BaseModel):
    enabled: bool = True
    primary: Literal["codex", "claude"] = "codex"
    fallback: Literal["claude", "codex", "none"] = "claude"
    codex: CommentClassifierCodexSpec = CommentClassifierCodexSpec()
    claude: CommentClassifierClaudeSpec = CommentClassifierClaudeSpec()


class OutboundGuardClaudeSpec(BaseModel):
    """Cheap Claude Code CLI pass used to classify outbound GitHub text."""

    model: str | None = "claude-sonnet-4-6"
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = "low"
    timeout_s: int = 60


class OutboundGuardConfig(BaseModel):
    enabled: bool = True
    fail_closed: bool = True
    claude: OutboundGuardClaudeSpec = OutboundGuardClaudeSpec()


class AnalyzersConfig(BaseModel):
    claude: ClaudeSpec = ClaudeSpec()
    codex: CodexSpec = CodexSpec()


class ProjectConfig(BaseModel):
    """Strong-typed per-project configuration."""

    name: str
    repo: str = Field(..., description="HTTPS GitHub clone URL")
    default_branch: str = "main"
    auto_merge: bool = False
    allow_fork_automerge: bool = False
    merge_method: Literal["squash", "merge", "rebase"] = "squash"
    risk_levels_for_automerge: list[Literal["trivial", "low", "medium", "high"]] = Field(
        default_factory=lambda: ["trivial", "low"]
    )
    analyzer: AnalyzersConfig = AnalyzersConfig()
    comment_classifier: CommentClassifierConfig = CommentClassifierConfig()
    outbound_guard: OutboundGuardConfig = OutboundGuardConfig()
    labels_prefix: str = "autoreview"
    enabled: bool = True
    triggers_workflow_dispatch: str | None = None

    @field_validator("repo")
    @classmethod
    def _check_repo_shape(cls, v: str) -> str:
        parsed = urlparse(v)
        if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
            raise ValueError(
                "repo must be a GitHub HTTPS URL, e.g. "
                "'https://github.com/owner/repo.git'"
            )
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if len(parts) != 2:
            raise ValueError(
                "repo must be a GitHub HTTPS URL, e.g. "
                "'https://github.com/owner/repo.git'"
            )
        if parsed.query or parsed.fragment:
            raise ValueError("repo URL must not include query string or fragment")
        return v.rstrip("/")

    @property
    def repo_full_name(self) -> str:
        parsed = urlparse(self.repo)
        owner, repo_name = parsed.path.strip("/").split("/", 1)
        return f"{owner}/{repo_name.removesuffix('.git')}"

    @property
    def clone_url(self) -> str:
        return f"https://github.com/{self.repo_full_name}.git"

    @property
    def owner(self) -> str:
        return self.repo_full_name.split("/", 1)[0]

    @property
    def repo_name(self) -> str:
        return self.repo_full_name.split("/", 1)[1]


@dataclass(frozen=True)
class Prompts:
    """Multi-line prompt templates loaded from per-project markdown files."""

    pr_review: str
    issue_triage: str
    risk_assessment: str
    maintainer_comment: str
    contributor_comment: str


@dataclass(frozen=True)
class LoadedProject:
    config: ProjectConfig
    prompts: Prompts
    project_dir: Path


def _read_prompt(project_dir: Path, name: str) -> str:
    path = project_dir / "prompts" / f"{name}.md"
    if not path.exists():
        raise FileNotFoundError(f"Missing prompt: {path}")
    return path.read_text(encoding="utf-8")


def load_project(project_dir: Path) -> LoadedProject:
    config_path = project_dir / "project.yaml"
    if not config_path.exists():
        raise FileNotFoundError(f"Missing project.yaml: {config_path}")
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    raw.setdefault("name", project_dir.name)
    cfg = ProjectConfig.model_validate(raw)
    prompts = Prompts(
        pr_review=_read_prompt(project_dir, "pr_review"),
        issue_triage=_read_prompt(project_dir, "issue_triage"),
        risk_assessment=_read_prompt(project_dir, "risk_assessment"),
        maintainer_comment=_read_prompt(project_dir, "maintainer_comment"),
        contributor_comment=_read_prompt(project_dir, "contributor_comment"),
    )
    return LoadedProject(config=cfg, prompts=prompts, project_dir=project_dir)


def load_all_projects(projects_dir: Path) -> list[LoadedProject]:
    if not projects_dir.exists():
        return []
    out: list[LoadedProject] = []
    for entry in sorted(projects_dir.iterdir()):
        if not entry.is_dir() or entry.name.startswith((".", "_")):
            continue
        if not (entry / "project.yaml").exists():
            continue
        loaded = load_project(entry)
        if loaded.config.enabled:
            out.append(loaded)
    return out
