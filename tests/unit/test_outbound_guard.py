from __future__ import annotations

from pathlib import Path

import pytest

from github_reviewer.projects import OutboundGuardConfig
from github_reviewer.workers.outbound_guard import (
    OutboundGuardModelResult,
    guard_outbound_text,
    scan_and_redact,
)


def test_scan_and_redact_known_token() -> None:
    token = "ghp_" + "A" * 36

    result = scan_and_redact(f"Do not publish {token}.")

    assert result.blocked is False
    assert result.tags == ["GITHUB_PAT"]
    assert token not in result.text
    assert "[REDACTED:GITHUB_PAT]" in result.text


@pytest.mark.asyncio
async def test_guard_never_sends_raw_detected_secret_to_model(tmp_path: Path) -> None:
    token = "ghp_" + "A" * 36

    async def fake_classifier(config, sanitized_text, workdir):
        assert token not in sanitized_text
        assert "[REDACTED:GITHUB_PAT]" in sanitized_text
        return (
            OutboundGuardModelResult(
                action="allow",
                risk="none",
                reason="redacted token placeholder is safe",
                safe_to_publish=True,
            ),
            None,
        )

    result = await guard_outbound_text(
        OutboundGuardConfig(),
        f"Token: {token}",
        workdir=tmp_path,
        classifier=fake_classifier,
    )

    assert result.blocked is False
    assert result.text == "Token: [REDACTED:GITHUB_PAT]"


@pytest.mark.asyncio
async def test_guard_blocks_private_key_without_model(tmp_path: Path) -> None:
    called = False

    async def fake_classifier(config, sanitized_text, workdir):
        nonlocal called
        called = True
        return None, None

    result = await guard_outbound_text(
        OutboundGuardConfig(),
        "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----",
        workdir=tmp_path,
        classifier=fake_classifier,
    )

    assert called is False
    assert result.blocked is True
    assert "PRIVATE_KEY_BLOCK" in result.reason


@pytest.mark.asyncio
async def test_guard_fails_closed_on_invalid_model_output(tmp_path: Path) -> None:
    async def fake_classifier(config, sanitized_text, workdir):
        return None, None

    result = await guard_outbound_text(
        OutboundGuardConfig(fail_closed=True),
        "normal review text",
        workdir=tmp_path,
        classifier=fake_classifier,
    )

    assert result.blocked is True
    assert result.risk == "high"
