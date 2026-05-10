"""Async GitHub REST client with rate-limit-aware backoff."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .auth import GitHubAuth
from .models import (
    CheckRun,
    Issue,
    IssueComment,
    Label,
    PullRequest,
    PullRequestReview,
    PullRequestReviewComment,
    Repo,
    WorkflowRun,
)

logger = logging.getLogger(__name__)

API_BASE = "https://api.github.com"


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str, payload: Any = None) -> None:
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status
        self.payload = payload


class GitHubClient:
    def __init__(
        self,
        auth: GitHubAuth,
        *,
        timeout: float = 30.0,
        max_retries: int = 5,
        on_call: callable | None = None,  # type: ignore[type-arg]
    ) -> None:
        self.auth = auth
        self._timeout = timeout
        self._max_retries = max_retries
        self._client: httpx.AsyncClient | None = None
        self._call_count = 0
        self._on_call = on_call

    async def __aenter__(self) -> GitHubClient:
        self._client = httpx.AsyncClient(timeout=self._timeout, base_url=API_BASE)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def call_count(self) -> int:
        return self._call_count

    async def _request(
        self, method: str, path: str, **kw: Any
    ) -> httpx.Response:
        if self._client is None:
            raise RuntimeError("GitHubClient must be used as an async context manager")
        headers = await self.auth.headers()
        headers.update(kw.pop("headers", {}) or {})

        attempt = 0
        while True:
            attempt += 1
            self._call_count += 1
            if self._on_call is not None:
                try:
                    self._on_call()
                except Exception:
                    pass
            resp = await self._client.request(method, path, headers=headers, **kw)
            if resp.status_code < 400:
                return resp

            # Primary rate limit
            if resp.status_code == 403 and resp.headers.get("X-RateLimit-Remaining") == "0":
                reset = int(resp.headers.get("X-RateLimit-Reset", "0"))
                now = int(time.time())
                wait = max(60, reset - now if reset else 60)
                logger.warning("GitHub primary rate-limit; sleeping %ss", wait)
                await asyncio.sleep(min(wait, 900))
                continue

            # Secondary rate limit / abuse detection
            if resp.status_code in (403, 429) and any(
                k.lower() == "retry-after" for k in resp.headers
            ):
                wait = int(
                    resp.headers.get("Retry-After")
                    or resp.headers.get("retry-after")
                    or "30"
                )
                logger.warning("GitHub secondary rate-limit; sleeping %ss", wait)
                await asyncio.sleep(min(wait, 600))
                continue

            # Transient 5xx
            if 500 <= resp.status_code < 600 and attempt < self._max_retries:
                wait = min(2 ** attempt, 30)
                logger.warning("GitHub %s; retrying in %ss", resp.status_code, wait)
                await asyncio.sleep(wait)
                continue

            # Hard error
            try:
                payload = resp.json()
                msg = payload.get("message") or resp.text
            except Exception:
                payload = None
                msg = resp.text
            raise GitHubError(resp.status_code, msg, payload)

    # ---------- pagination ----------

    async def _paginate(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        key: str | None = None,
    ) -> AsyncIterator[Any]:
        """Iterate over a paginated GitHub list.

        Some endpoints return a bare JSON array (`/issues`, `/pulls`); others
        wrap the array in an object (`/actions/runs` → `{"total_count":N,
        "workflow_runs":[...]}`). Pass `key="workflow_runs"` (etc.) for the
        wrapped variant so we yield list items, not the wrapper.
        """

        page = 1
        params = dict(params or {})
        params.setdefault("per_page", 100)
        while True:
            params["page"] = page
            resp = await self._request("GET", path, params=params)
            data = resp.json()
            if isinstance(data, list):
                for entry in data:
                    yield entry
            elif key is not None and isinstance(data, dict):
                for entry in data.get(key, []) or []:
                    yield entry
            else:
                # Endpoint returned a non-list object and we have no wrapper
                # key, so yield it once.
                yield data
                return
            if "next" not in (resp.links or {}):
                return
            page += 1

    # ---------- PRs ----------

    async def get_repo(self, owner: str, repo: str) -> Repo:
        resp = await self._request("GET", f"/repos/{owner}/{repo}")
        return Repo.model_validate(resp.json())

    async def list_open_prs(self, owner: str, repo: str) -> list[PullRequest]:
        path = f"/repos/{owner}/{repo}/pulls"
        out: list[PullRequest] = []
        async for entry in self._paginate(path, {"state": "open", "sort": "updated"}):
            out.append(PullRequest.model_validate(entry))
        return out

    async def get_pr(self, owner: str, repo: str, number: int) -> PullRequest:
        resp = await self._request("GET", f"/repos/{owner}/{repo}/pulls/{number}")
        return PullRequest.model_validate(resp.json())

    async def get_pr_diff(self, owner: str, repo: str, number: int) -> str:
        resp = await self._request(
            "GET",
            f"/repos/{owner}/{repo}/pulls/{number}",
            headers={"Accept": "application/vnd.github.v3.diff"},
        )
        return resp.text

    async def get_pr_files(
        self, owner: str, repo: str, number: int
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        async for entry in self._paginate(
            f"/repos/{owner}/{repo}/pulls/{number}/files"
        ):
            out.append(entry)
        return out

    async def merge_pr(
        self,
        owner: str,
        repo: str,
        number: int,
        method: str = "squash",
        commit_title: str | None = None,
        sha: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"merge_method": method}
        if commit_title:
            body["commit_title"] = commit_title
        if sha:
            body["sha"] = sha
        resp = await self._request(
            "PUT", f"/repos/{owner}/{repo}/pulls/{number}/merge", json=body
        )
        return resp.json()

    async def create_pr_review(
        self,
        owner: str,
        repo: str,
        number: int,
        body: str,
        event: str = "COMMENT",
        comments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"body": body, "event": event}
        if comments:
            payload["comments"] = comments
        resp = await self._request(
            "POST", f"/repos/{owner}/{repo}/pulls/{number}/reviews", json=payload
        )
        return resp.json()

    async def list_pr_reviews(
        self, owner: str, repo: str, number: int
    ) -> list[PullRequestReview]:
        out: list[PullRequestReview] = []
        async for entry in self._paginate(
            f"/repos/{owner}/{repo}/pulls/{number}/reviews"
        ):
            out.append(PullRequestReview.model_validate(entry))
        return out

    async def list_pr_review_comments(
        self, owner: str, repo: str, number: int
    ) -> list[PullRequestReviewComment]:
        out: list[PullRequestReviewComment] = []
        async for entry in self._paginate(
            f"/repos/{owner}/{repo}/pulls/{number}/comments"
        ):
            out.append(PullRequestReviewComment.model_validate(entry))
        return out

    # ---------- Issues + comments ----------

    async def list_open_issues(
        self, owner: str, repo: str
    ) -> list[Issue]:
        out: list[Issue] = []
        async for entry in self._paginate(
            f"/repos/{owner}/{repo}/issues",
            {"state": "open", "sort": "updated"},
        ):
            issue = Issue.model_validate(entry)
            if issue.pull_request is None:  # exclude PRs returned by /issues
                out.append(issue)
        return out

    async def list_issue_comments(
        self, owner: str, repo: str, number: int
    ) -> list[IssueComment]:
        out: list[IssueComment] = []
        async for entry in self._paginate(
            f"/repos/{owner}/{repo}/issues/{number}/comments"
        ):
            out.append(IssueComment.model_validate(entry))
        return out

    async def add_issue_comment(
        self, owner: str, repo: str, number: int, body: str
    ) -> dict[str, Any]:
        resp = await self._request(
            "POST",
            f"/repos/{owner}/{repo}/issues/{number}/comments",
            json={"body": body},
        )
        return resp.json()

    # ---------- Labels ----------

    async def list_repo_labels(self, owner: str, repo: str) -> list[Label]:
        out: list[Label] = []
        async for entry in self._paginate(f"/repos/{owner}/{repo}/labels"):
            out.append(Label.model_validate(entry))
        return out

    async def add_labels(
        self, owner: str, repo: str, number: int, labels: list[str]
    ) -> None:
        if not labels:
            return
        await self._request(
            "POST",
            f"/repos/{owner}/{repo}/issues/{number}/labels",
            json={"labels": labels},
        )

    async def remove_label(
        self, owner: str, repo: str, number: int, label: str
    ) -> None:
        try:
            await self._request(
                "DELETE",
                f"/repos/{owner}/{repo}/issues/{number}/labels/{label}",
            )
        except GitHubError as e:
            if e.status != 404:
                raise

    async def ensure_label(
        self,
        owner: str,
        repo: str,
        name: str,
        color: str,
        description: str,
    ) -> None:
        try:
            await self.create_label(owner, repo, name, color, description)
        except GitHubError as e:
            if e.status == 422:
                # already exists; patch color/description for consistency
                await self.update_label(owner, repo, name, color, description)
            else:
                raise

    async def create_label(
        self,
        owner: str,
        repo: str,
        name: str,
        color: str,
        description: str,
    ) -> None:
        await self._request(
            "POST",
            f"/repos/{owner}/{repo}/labels",
            json={"name": name, "color": color, "description": description},
        )

    async def update_label(
        self,
        owner: str,
        repo: str,
        name: str,
        color: str,
        description: str,
    ) -> None:
        await self._request(
            "PATCH",
            f"/repos/{owner}/{repo}/labels/{name}",
            json={
                "new_name": name,
                "color": color,
                "description": description,
            },
        )

    # ---------- Checks / Workflow runs ----------

    async def list_check_runs(
        self, owner: str, repo: str, sha: str
    ) -> list[CheckRun]:
        resp = await self._request(
            "GET", f"/repos/{owner}/{repo}/commits/{sha}/check-runs"
        )
        data = resp.json()
        return [CheckRun.model_validate(r) for r in data.get("check_runs", [])]

    async def list_workflow_runs_for_sha(
        self, owner: str, repo: str, sha: str
    ) -> list[WorkflowRun]:
        return await self.list_workflow_runs(owner, repo, head_sha=sha)

    async def list_workflow_runs(
        self,
        owner: str,
        repo: str,
        *,
        head_sha: str | None = None,
        limit: int | None = None,
    ) -> list[WorkflowRun]:
        out: list[WorkflowRun] = []
        params: dict[str, Any] = {}
        if head_sha:
            params["head_sha"] = head_sha
        if limit is not None:
            params["per_page"] = min(max(limit, 1), 100)
        async for entry in self._paginate(
            f"/repos/{owner}/{repo}/actions/runs",
            params,
            key="workflow_runs",
        ):
            out.append(WorkflowRun.model_validate(entry))
            if limit is not None and len(out) >= limit:
                break
        return out

    async def approve_workflow_run(
        self, owner: str, repo: str, run_id: int
    ) -> None:
        await self._request(
            "POST", f"/repos/{owner}/{repo}/actions/runs/{run_id}/approve"
        )

    async def trigger_workflow_dispatch(
        self,
        owner: str,
        repo: str,
        workflow_file: str,
        ref: str,
        inputs: dict[str, str] | None = None,
    ) -> None:
        await self._request(
            "POST",
            f"/repos/{owner}/{repo}/actions/workflows/{workflow_file}/dispatches",
            json={"ref": ref, "inputs": inputs or {}},
        )

    # ---------- CODEOWNERS ----------

    async def get_codeowners(self, owner: str, repo: str) -> str | None:
        for path in (
            ".github/CODEOWNERS",
            "CODEOWNERS",
            "docs/CODEOWNERS",
        ):
            try:
                resp = await self._request(
                    "GET",
                    f"/repos/{owner}/{repo}/contents/{path}",
                    headers={"Accept": "application/vnd.github.v3.raw"},
                )
                return resp.text
            except GitHubError as e:
                if e.status == 404:
                    continue
                raise
        return None
