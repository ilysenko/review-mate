"""Strongly-typed projections of GitHub API JSON. We only model what we use."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Loose(BaseModel):
    model_config = ConfigDict(extra="ignore")


class User(_Loose):
    login: str
    id: int
    type: str = "User"


class Label(_Loose):
    name: str
    color: str | None = None
    description: str | None = None


class Repo(_Loose):
    name: str
    full_name: str
    fork: bool = False


class GitRef(_Loose):
    ref: str
    sha: str
    label: str | None = None
    user: User | None = None
    repo: Repo | None = None


class PullRequest(_Loose):
    number: int
    state: Literal["open", "closed"]
    draft: bool = False
    title: str
    body: str | None = None
    user: User
    labels: list[Label] = Field(default_factory=list)
    head: GitRef
    base: GitRef
    mergeable: bool | None = None
    mergeable_state: str | None = None
    merged: bool = False
    merge_commit_sha: str | None = None
    html_url: str
    created_at: datetime
    updated_at: datetime
    author_association: str = "NONE"


class Issue(_Loose):
    number: int
    state: Literal["open", "closed"]
    title: str
    body: str | None = None
    user: User
    labels: list[Label] = Field(default_factory=list)
    pull_request: dict | None = None
    html_url: str
    created_at: datetime
    updated_at: datetime
    author_association: str = "NONE"
    comments: int = 0


class IssueComment(_Loose):
    id: int
    user: User
    body: str | None = None
    created_at: datetime
    updated_at: datetime
    author_association: str = "NONE"


class PullRequestReview(_Loose):
    id: int
    user: User
    body: str | None = None
    state: str
    submitted_at: datetime | None = None
    commit_id: str | None = None
    author_association: str = "NONE"


class PullRequestReviewComment(_Loose):
    id: int
    user: User
    body: str | None = None
    created_at: datetime
    updated_at: datetime
    path: str | None = None
    line: int | None = None
    original_line: int | None = None
    commit_id: str | None = None
    author_association: str = "NONE"


class CheckRun(_Loose):
    id: int
    name: str
    status: Literal["queued", "in_progress", "completed", "waiting", "pending"]
    conclusion: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    html_url: str | None = None


class WorkflowRun(_Loose):
    id: int
    name: str | None = None
    status: str
    conclusion: str | None = None
    head_sha: str
    event: str
    html_url: str
