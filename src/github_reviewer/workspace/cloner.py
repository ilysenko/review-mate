"""Per-PR ephemeral git clones (cheap via `--shared --reference`)."""

from __future__ import annotations

import asyncio
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_LRU_LIMIT_BYTES = 5 * 1024 * 1024 * 1024  # 5 GiB


@dataclass(frozen=True)
class Clone:
    path: Path
    sha: str
    ref: str


class CloneError(RuntimeError):
    pass


async def _run(*cmd: str, cwd: Path | None = None) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await proc.communicate()
    return (
        proc.returncode or 0,
        stdout_b.decode("utf-8", "replace"),
        stderr_b.decode("utf-8", "replace"),
    )


class Cloner:
    """Manages /app/data/worktrees/<repo>/<num>-<sha7>/ ephemeral clones."""

    def __init__(
        self,
        worktrees_root: Path,
        lru_limit_bytes: int = DEFAULT_LRU_LIMIT_BYTES,
    ) -> None:
        self.worktrees_root = worktrees_root
        self.lru_limit_bytes = lru_limit_bytes

    def _target_dir(self, repo_full: str, number: int, sha: str) -> Path:
        safe_repo = repo_full.replace("/", "__")
        return self.worktrees_root / safe_repo / f"{number}-{sha[:7]}"

    async def clone_pr(
        self,
        *,
        reference_repo: Path,
        repo_full: str,
        pr_number: int,
        head_sha: str,
        head_ref: str,
        head_repo_clone_url: str,
    ) -> Clone:
        """Clone the PR head into a fresh ephemeral dir.

        Strategy:
        1. `git clone --shared --no-checkout` from the read-only reference repo
           (objects are shared via alternates, so this is cheap).
        2. `git fetch` the PR head from its remote (handles forks).
        3. `git checkout` the head SHA (detached).
        """

        target = self._target_dir(repo_full, pr_number, head_sha)
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        target.parent.mkdir(parents=True, exist_ok=True)

        rc, out, err = await _run(
            "git", "clone", "--shared", "--no-checkout",
            str(reference_repo), str(target),
        )
        if rc != 0:
            raise CloneError(f"git clone failed: {err.strip() or out.strip()}")

        # Fetch the head SHA explicitly (works for forks too).
        rc, _, err = await _run(
            "git", "fetch", "--depth=200", head_repo_clone_url, head_sha,
            cwd=target,
        )
        if rc != 0:
            # Fall back to fetching the ref name from origin (same-repo PRs).
            rc, _, err2 = await _run(
                "git", "fetch", "origin",
                f"+refs/pull/{pr_number}/head:refs/pull/{pr_number}/head",
                cwd=target,
            )
            if rc != 0:
                raise CloneError(
                    f"git fetch head failed: {err.strip()} / {err2.strip()}"
                )

        rc, _, err = await _run(
            "git", "-c", "advice.detachedHead=false",
            "checkout", "--detach", head_sha,
            cwd=target,
        )
        if rc != 0:
            raise CloneError(f"git checkout {head_sha} failed: {err.strip()}")

        await self._cleanup_lru()
        return Clone(path=target, sha=head_sha, ref=head_ref)

    async def cleanup(self, clone: Clone) -> None:
        try:
            shutil.rmtree(clone.path, ignore_errors=True)
        except Exception:
            logger.exception("Failed to cleanup clone %s", clone.path)

    async def _cleanup_lru(self) -> None:
        if not self.worktrees_root.exists():
            return
        entries: list[tuple[float, int, Path]] = []
        for repo_dir in self.worktrees_root.iterdir():
            if not repo_dir.is_dir():
                continue
            for clone_dir in repo_dir.iterdir():
                if not clone_dir.is_dir():
                    continue
                try:
                    stat = clone_dir.stat()
                except OSError:
                    continue
                size = sum(
                    f.stat().st_size for f in clone_dir.rglob("*") if f.is_file()
                )
                entries.append((stat.st_mtime, size, clone_dir))

        total = sum(size for _, size, _ in entries)
        if total <= self.lru_limit_bytes:
            return

        entries.sort(key=lambda e: e[0])  # oldest first
        for _, size, path in entries:
            if total <= self.lru_limit_bytes:
                break
            shutil.rmtree(path, ignore_errors=True)
            total -= size
