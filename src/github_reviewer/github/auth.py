"""GitHub auth abstraction. PAT today, GitHub App swap-in tomorrow."""

from __future__ import annotations

from typing import Protocol


class GitHubAuth(Protocol):
    async def headers(self) -> dict[str, str]: ...


class PATAuth:
    def __init__(self, token: str) -> None:
        if not token:
            raise ValueError("GITHUB_TOKEN is empty")
        self._token = token

    async def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "github-review-mate/0.1",
        }
