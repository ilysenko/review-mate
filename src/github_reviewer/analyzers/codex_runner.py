"""Run OpenAI Codex (`codex exec`) inside the cloned repo."""

from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path

from .base import (
    Analyzer,
    AnalyzerError,
    AnalyzerRawResult,
    run_subprocess,
    scrubbed_env,
)

logger = logging.getLogger(__name__)

CODEX_HARDENING_ARGS = (
    "--ephemeral",
    "--ignore-user-config",
    "--ignore-rules",
    "--disable",
    "apps",
    "--disable",
    "enable_mcp_apps",
    "--disable",
    "browser_use",
    "--disable",
    "browser_use_external",
    "--disable",
    "plugins",
    "--disable",
    "multi_agent",
    "--disable",
    "computer_use",
    "--disable",
    "image_generation",
    "--disable",
    "tool_search",
    "--disable",
    "hooks",
    "-c",
    "project_doc_max_bytes=0",
    "--sandbox",
    "read-only",
)


class CodexAnalyzer:
    name = "codex"

    def __init__(
        self,
        *,
        model: str | None = None,
        reasoning_effort: str | None = None,
        binary: str = "codex",
        extra_args: tuple[str, ...] = (),
    ) -> None:
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.binary = binary
        self.extra_args = extra_args

    async def run(
        self, prompt: str, workdir: Path, *, timeout_s: int
    ) -> AnalyzerRawResult:
        if shutil.which(self.binary) is None:
            return AnalyzerRawResult(
                name=self.name,
                raw_text="",
                duration_ms=0,
                error=f"binary {self.binary!r} not on PATH",
            )

        cmd = build_codex_command(
            prompt=prompt,
            workdir=workdir,
            binary=self.binary,
            model=self.model,
            reasoning_effort=self.reasoning_effort,
            extra_args=self.extra_args,
        )

        env = scrubbed_env()
        # Auth: codex reads OAuth tokens from $HOME/.codex/auth.json populated
        # via `make sync-auth`. No API key is set in env.

        started = time.monotonic()
        try:
            rc, stdout, stderr = await run_subprocess(
                cmd, workdir, timeout_s=timeout_s, env=env,
            )
        except AnalyzerError as e:
            return AnalyzerRawResult(
                name=self.name,
                raw_text="",
                duration_ms=int((time.monotonic() - started) * 1000),
                error=str(e),
            )

        duration_ms = int((time.monotonic() - started) * 1000)
        if rc != 0:
            return AnalyzerRawResult(
                name=self.name,
                raw_text=stdout,
                duration_ms=duration_ms,
                error=f"codex exited {rc}: {stderr.strip()[:300]}",
            )
        return AnalyzerRawResult(
            name=self.name, raw_text=stdout, duration_ms=duration_ms
        )


_check: type[Analyzer] = CodexAnalyzer


def build_codex_command(
    *,
    prompt: str,
    workdir: Path,
    binary: str = "codex",
    model: str | None = None,
    reasoning_effort: str | None = None,
    extra_args: tuple[str, ...] = (),
) -> list[str]:
    cmd: list[str] = [
        binary,
        "exec",
        "--skip-git-repo-check",
        "--cd",
        str(workdir),
        *CODEX_HARDENING_ARGS,
    ]
    if model:
        cmd.extend(["--model", model])
    if reasoning_effort:
        cmd.extend(["-c", f"model_reasoning_effort={reasoning_effort}"])
    cmd.extend(extra_args)
    cmd.append(prompt)
    return cmd
