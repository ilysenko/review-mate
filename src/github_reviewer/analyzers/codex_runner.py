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

        cmd: list[str] = [
            self.binary,
            "exec",
            "--skip-git-repo-check",
            "--cd", str(workdir),
        ]
        if self.model:
            cmd.extend(["--model", self.model])
        if self.reasoning_effort:
            cmd.extend(["-c", f"model_reasoning_effort={self.reasoning_effort}"])
        cmd.extend(self.extra_args)
        cmd.append(prompt)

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
