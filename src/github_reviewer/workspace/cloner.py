"""Managed reference repos plus cheap per-PR `--shared` clones."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_LRU_LIMIT_BYTES = 5 * 1024 * 1024 * 1024  # 5 GiB
DEFAULT_GIT_TIMEOUT_S = 300


@dataclass(frozen=True)
class Clone:
    path: Path
    sha: str
    ref: str


class CloneError(RuntimeError):
    pass


async def _run(
    *cmd: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout_s: int = DEFAULT_GIT_TIMEOUT_S,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd) if cwd else None,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(), timeout=timeout_s
        )
    except TimeoutError:
        proc.kill()
        stdout_b, stderr_b = await proc.communicate()
        return (
            124,
            stdout_b.decode("utf-8", "replace"),
            (
                stderr_b.decode("utf-8", "replace").rstrip()
                + f"\ngit command timed out after {timeout_s}s"
            ).strip(),
        )
    return (
        proc.returncode or 0,
        stdout_b.decode("utf-8", "replace"),
        stderr_b.decode("utf-8", "replace"),
    )


def _safe_repo_dir(repo_full: str) -> str:
    return repo_full.replace("/", "__")


def _git_auth_env(token: str | None) -> dict[str, str] | None:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "/bin/true"
    env["SSH_ASKPASS"] = "/bin/true"
    env["GCM_INTERACTIVE"] = "Never"
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
            }
        )
    return env


class Cloner:
    """Manages reference repos plus per-PR ephemeral clones."""

    def __init__(
        self,
        worktrees_root: Path,
        reference_repos_root: Path,
        lru_limit_bytes: int = DEFAULT_LRU_LIMIT_BYTES,
    ) -> None:
        self.worktrees_root = worktrees_root
        self.reference_repos_root = reference_repos_root
        self.lru_limit_bytes = lru_limit_bytes

    def _target_dir(self, repo_full: str, number: int, sha: str) -> Path:
        return self.worktrees_root / _safe_repo_dir(repo_full) / f"{number}-{sha[:7]}"

    def reference_dir(self, repo_full: str) -> Path:
        return self.reference_repos_root / _safe_repo_dir(repo_full)

    async def ensure_reference_repo(
        self,
        *,
        repo_full: str,
        clone_url: str,
        default_branch: str,
        github_token: str | None,
    ) -> Path:
        """Return the managed local reference repo, cloning/fetching as needed."""

        target = self.reference_dir(repo_full)
        auth_env = _git_auth_env(github_token)
        target.parent.mkdir(parents=True, exist_ok=True)

        if not target.exists():
            rc, out, err = await _run(
                "git", "clone", "--no-tags", clone_url, str(target), env=auth_env,
            )
            if rc != 0:
                shutil.rmtree(target, ignore_errors=True)
                raise CloneError(
                    f"git clone reference failed: {err.strip() or out.strip()}"
                )
        elif not (target / ".git").exists():
            raise CloneError(f"reference path exists but is not a git repo: {target}")

        rc, out, err = await _run(
            "git", "remote", "set-url", "origin", clone_url, cwd=target,
        )
        if rc != 0:
            raise CloneError(f"git remote set-url failed: {err.strip() or out.strip()}")

        rc, out, err = await _run(
            "git", "fetch", "--prune", "origin",
            "+refs/heads/*:refs/remotes/origin/*",
            cwd=target,
            env=auth_env,
        )
        if rc != 0:
            raise CloneError(f"git fetch reference failed: {err.strip() or out.strip()}")

        rc, out, err = await _run(
            "git", "checkout", "-B", default_branch, f"origin/{default_branch}",
            cwd=target,
        )
        if rc != 0:
            raise CloneError(
                f"git checkout reference {default_branch} failed: "
                f"{err.strip() or out.strip()}"
            )
        rc, out, err = await _run(
            "git", "reset", "--hard", f"origin/{default_branch}", cwd=target,
        )
        if rc != 0:
            raise CloneError(f"git reset reference failed: {err.strip() or out.strip()}")
        rc, out, err = await _run("git", "clean", "-fdx", cwd=target)
        if rc != 0:
            raise CloneError(f"git clean reference failed: {err.strip() or out.strip()}")
        return target

    async def clone_pr(
        self,
        *,
        reference_repo: Path,
        repo_full: str,
        pr_number: int,
        head_sha: str,
        head_ref: str,
        head_repo_clone_url: str,
        github_token: str | None,
    ) -> Clone:
        """Clone the PR head into a fresh ephemeral dir.

        Strategy:
        1. `git clone --shared --no-checkout` from the read-only reference repo
           (objects are shared via alternates, so this is cheap).
        2. `git fetch` the PR head from its remote (handles forks).
        3. `git checkout` the head SHA (detached).
        """

        target = self._target_dir(repo_full, pr_number, head_sha)
        auth_env = _git_auth_env(github_token)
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
            env=auth_env,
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
