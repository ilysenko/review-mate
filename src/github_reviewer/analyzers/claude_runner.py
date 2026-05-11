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

CLAUDE_READ_ONLY_TOOLS = "Read,Grep,Glob"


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

        cmd = build_claude_command(
            binary=self.binary,
            model=self.model,
            effort=self.effort,
            fallback_model=self.fallback_model,
            max_turns=self.max_turns,
            extra_args=self.extra_args,
        )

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


def build_claude_command(
    *,
    binary: str = "claude",
    model: str | None = None,
    effort: str | None = None,
    fallback_model: str | None = None,
    max_turns: int = 30,
    tools: str = CLAUDE_READ_ONLY_TOOLS,
    extra_args: tuple[str, ...] = (),
) -> list[str]:
    cmd: list[str] = [
        binary,
        "--print",
        "--output-format",
        "text",
        "--tools",
        tools,
        "--setting-sources",
        "user",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-chrome",
        "--no-session-persistence",
        "--max-turns",
        str(max_turns),
    ]
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--effort", effort])
    if fallback_model:
        cmd.extend(["--fallback-model", fallback_model])
    cmd.extend(extra_args)
    return cmd
