"""Run Claude Code (`claude -p`) in headless mode inside the cloned repo."""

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


class ClaudeAnalyzer:
    name = "claude"

    def __init__(
        self,
        *,
        model: str | None = None,
        effort: str | None = None,
        fallback_model: str | None = None,
        max_turns: int = 30,
        binary: str = "claude",
        extra_args: tuple[str, ...] = (),
    ) -> None:
        self.model = model
        self.effort = effort
        self.fallback_model = fallback_model
        self.max_turns = max_turns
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
            "--print",
            "--output-format", "text",
            "--permission-mode", "bypassPermissions",
            "--max-turns", str(self.max_turns),
        ]
        if self.model:
            cmd.extend(["--model", self.model])
        if self.effort:
            cmd.extend(["--effort", self.effort])
        if self.fallback_model:
            cmd.extend(["--fallback-model", self.fallback_model])
        cmd.extend(self.extra_args)

        env = scrubbed_env()
        # Auth: claude reads OAuth tokens from $HOME/.claude/.credentials.json
        # populated via `make sync-auth`. No API key is set in env.

        started = time.monotonic()
        try:
            rc, stdout, stderr = await run_subprocess(
                cmd, workdir, timeout_s=timeout_s, env=env, stdin_input=prompt,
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
                error=f"claude exited {rc}: {stderr.strip()[:300]}",
            )
        return AnalyzerRawResult(
            name=self.name, raw_text=stdout, duration_ms=duration_ms
        )


# Type narrowing
_check: type[Analyzer] = ClaudeAnalyzer
