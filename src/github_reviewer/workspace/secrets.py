"""Pre-prompt secret scan via gitleaks + redaction helpers."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# Patterns used as a last-line defense for redaction (independent of gitleaks output).
_REDACT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AWS_ACCESS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GITHUB_PAT", re.compile(r"\bghp_[A-Za-z0-9]{36}\b")),
    ("GITHUB_FINE_PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{60,}")),
    ("OPENAI_KEY", re.compile(r"\bsk-[A-Za-z0-9]{32,}\b")),
    ("ANTHROPIC_KEY", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}\b")),
    ("GENERIC_BEARER", re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{20,}", re.IGNORECASE)),
    ("PRIVATE_KEY_BLOCK", re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----[\s\S]+?-----END [A-Z ]+PRIVATE KEY-----")),
)


@dataclass(frozen=True)
class SecretFinding:
    rule: str
    file: str | None
    line: int | None
    description: str


def redact(text: str) -> str:
    """Best-effort redaction. Used before persisting raw analyzer outputs."""

    out = text
    for tag, pattern in _REDACT_PATTERNS:
        out = pattern.sub(f"[REDACTED:{tag}]", out)
    return out


async def scan_directory(target: Path) -> list[SecretFinding]:
    """Run gitleaks against `target`. Returns empty list if gitleaks is missing."""

    if shutil.which("gitleaks") is None:
        logger.warning("gitleaks not on PATH; skipping pre-prompt secret scan")
        return []

    proc = await asyncio.create_subprocess_exec(
        "gitleaks", "detect",
        "--no-git",
        "--source", str(target),
        "--report-format", "json",
        "--report-path", "/dev/stdout",
        "--exit-code", "0",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await proc.communicate()
    if proc.returncode not in (0, 1):
        logger.warning(
            "gitleaks exited %s: %s",
            proc.returncode,
            stderr_b.decode("utf-8", "replace")[:300],
        )
        return []
    raw = stdout_b.decode("utf-8", "replace").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("gitleaks output not JSON; ignoring")
        return []
    findings: list[SecretFinding] = []
    for entry in data:
        findings.append(
            SecretFinding(
                rule=str(entry.get("RuleID") or entry.get("Rule") or "unknown"),
                file=entry.get("File"),
                line=entry.get("StartLine"),
                description=str(entry.get("Description") or "")[:200],
            )
        )
    return findings


def summarize_findings(findings: list[SecretFinding]) -> str:
    if not findings:
        return ""
    lines = ["The bot detected possible secrets in this PR's diff:", ""]
    for f in findings[:20]:
        loc = ""
        if f.file:
            loc = f.file
            if f.line:
                loc += f":{f.line}"
        lines.append(f"- **{f.rule}** {loc} — {f.description}".rstrip())
    if len(findings) > 20:
        lines.append(f"- … and {len(findings) - 20} more")
    lines.append("")
    lines.append(
        "Raw diff was **not** sent to the analyzers. A human must triage this PR."
    )
    return "\n".join(lines)
