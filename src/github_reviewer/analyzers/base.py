"""Analyzer protocol + structured result models."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, Field, ValidationError

logger = logging.getLogger(__name__)


# ---------- structured outputs ----------

PRVerdict = Literal["trivial", "low", "medium", "high", "needs-info"]


class PRAnalyzerResult(BaseModel):
    verdict: PRVerdict
    summary: str
    risks: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    references: list[str] = Field(default_factory=list)
    confidence: float = 0.5


IssueAction = Literal["needs-info", "needs-human", "answered"]
IssueCategory = Literal["bug", "feature", "question"]
IssueSeverity = Literal["low", "medium", "high"]


class IssueAnalyzerResult(BaseModel):
    category: IssueCategory
    severity: IssueSeverity
    duplicate_of: int | None = None
    missing_info: list[str] = Field(default_factory=list)
    action: IssueAction
    suggested_reply: str | None = None
    summary: str


# ---------- raw subprocess output ----------

@dataclass
class AnalyzerRawResult:
    name: str
    raw_text: str
    duration_ms: int
    error: str | None = None


class AnalyzerError(RuntimeError):
    pass


class Analyzer(Protocol):
    name: str

    async def run(
        self, prompt: str, workdir: Path, *, timeout_s: int
    ) -> AnalyzerRawResult: ...


# ---------- subprocess helper ----------
#
# Subprocess env policy:
#   - inherit HOME (so claude/codex find their OAuth tokens in the bot HOME)
#     and PATH (so the CLIs are discoverable);
#   - drop GitHub token vars so the CLIs cannot push or call the GitHub API
#     under the bot's identity;
#   - drop LLM API key vars too; Pro-OAuth covers all analyzer/classifier inference.

OUTPUT_CAP_BYTES = 4 * 1024 * 1024  # 4 MiB
DROP_ENV = (
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITHUB_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
)


def scrubbed_env(extra_drop: tuple[str, ...] = ()) -> dict[str, str]:
    drop = {*DROP_ENV, *extra_drop}
    return {k: v for k, v in os.environ.items() if k not in drop}


async def run_subprocess(
    cmd: list[str],
    cwd: Path,
    *,
    timeout_s: int,
    env: dict[str, str] | None = None,
    stdin_input: str | None = None,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd),
        stdin=(
            asyncio.subprocess.PIPE
            if stdin_input is not None
            else asyncio.subprocess.DEVNULL
        ),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(stdin_input.encode("utf-8") if stdin_input else None),
            timeout=timeout_s,
        )
    except TimeoutError:
        proc.kill()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except TimeoutError:
            pass
        raise AnalyzerError(f"timeout after {timeout_s}s") from None

    stdout = stdout_b[:OUTPUT_CAP_BYTES].decode("utf-8", "replace")
    stderr = stderr_b[:OUTPUT_CAP_BYTES].decode("utf-8", "replace")
    return proc.returncode or 0, stdout, stderr


# ---------- JSON extraction ----------

_FENCED = re.compile(r"```(?:json)?\s*\n([\s\S]*?)```", re.MULTILINE)


def extract_json(text: str) -> dict | None:
    """Pull a JSON object from analyzer output. Last match wins."""

    # 1. Fenced ```json blocks (most explicit).
    fenced = list(_FENCED.finditer(text))
    for m in reversed(fenced):
        try:
            obj = json.loads(m.group(1).strip())
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue

    # 2. Brace-balanced scan; collect every well-formed top-level object.
    candidates: list[dict] = []
    depth = 0
    start = -1
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                try:
                    obj = json.loads(text[start : i + 1])
                    if isinstance(obj, dict):
                        candidates.append(obj)
                except json.JSONDecodeError:
                    pass
                start = -1
    return candidates[-1] if candidates else None


def parse_pr_result(text: str) -> PRAnalyzerResult | None:
    obj = extract_json(text)
    if obj is None:
        return None
    try:
        return PRAnalyzerResult.model_validate(obj)
    except ValidationError as e:
        logger.warning("PR analyzer JSON failed schema: %s", e)
        return None


def parse_issue_result(text: str) -> IssueAnalyzerResult | None:
    obj = extract_json(text)
    if obj is None:
        return None
    obj = _normalize_issue_payload(obj)
    try:
        return IssueAnalyzerResult.model_validate(obj)
    except ValidationError as e:
        logger.warning("Issue analyzer JSON failed schema: %s", e)
        return None


def _normalize_issue_payload(obj: dict) -> dict:
    """Make common LLM shape slips non-fatal without changing decisions.

    Issue analyzers sometimes return ``summary: null`` for ``action=answered``
    because the public reply lives in ``suggested_reply``. The bot can still act
    safely in that case, so synthesize a maintainer summary instead of treating
    the whole analyzer result as failed.
    """

    out = dict(obj)
    summary = out.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        suggested_reply = out.get("suggested_reply")
        if isinstance(suggested_reply, str) and suggested_reply.strip():
            out["summary"] = suggested_reply.strip()
        else:
            out["summary"] = "Analyzer did not provide a maintainer summary."
    if out.get("missing_info") is None:
        out["missing_info"] = []
    return out
