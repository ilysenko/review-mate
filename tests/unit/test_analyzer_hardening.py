from __future__ import annotations

from pathlib import Path

from github_reviewer.analyzers.claude_runner import CLAUDE_READ_ONLY_TOOLS, build_claude_command
from github_reviewer.analyzers.codex_runner import build_codex_command
from github_reviewer.analyzers.comment_classifier import _build_analyzer
from github_reviewer.projects import CommentClassifierConfig


def test_claude_command_is_hardened_and_read_only() -> None:
    cmd = build_claude_command(max_turns=3)

    assert "--permission-mode" not in cmd
    assert "bypassPermissions" not in cmd
    assert "--dangerously-skip-permissions" not in cmd
    assert "--strict-mcp-config" in cmd
    assert "--disable-slash-commands" in cmd
    assert "--no-chrome" in cmd
    assert "--no-session-persistence" in cmd
    assert cmd[cmd.index("--setting-sources") + 1] == "user"
    assert cmd[cmd.index("--tools") + 1] == CLAUDE_READ_ONLY_TOOLS


def test_codex_command_ignores_user_config_and_runs_read_only() -> None:
    cmd = build_codex_command(prompt="review", workdir=Path("/repo"))

    assert "--ephemeral" in cmd
    assert "--ignore-user-config" in cmd
    assert "--ignore-rules" in cmd
    assert "project_doc_max_bytes=0" in cmd
    assert "--sandbox" in cmd
    assert cmd[cmd.index("--sandbox") + 1] == "read-only"
    assert "--dangerously-bypass-approvals-and-sandbox" not in cmd

    disabled = {cmd[index + 1] for index, token in enumerate(cmd[:-1]) if token == "--disable"}
    assert {
        "apps",
        "enable_mcp_apps",
        "browser_use",
        "browser_use_external",
        "plugins",
        "multi_agent",
        "computer_use",
        "image_generation",
        "tool_search",
        "hooks",
    } <= disabled


def test_comment_classifier_uses_hardened_analyzers() -> None:
    config = CommentClassifierConfig()

    codex, _ = _build_analyzer("codex", config)
    claude, _ = _build_analyzer("claude", config)

    codex_cmd = build_codex_command(
        prompt="classify",
        workdir=Path("/repo"),
        model=codex.model,
        reasoning_effort=codex.reasoning_effort,
        extra_args=codex.extra_args,
    )
    claude_cmd = build_claude_command(
        model=claude.model,
        effort=claude.effort,
        max_turns=claude.max_turns,
        extra_args=claude.extra_args,
    )

    assert "--ignore-user-config" in codex_cmd
    assert "--sandbox" in codex_cmd
    assert "bypassPermissions" not in claude_cmd
    assert "--strict-mcp-config" in claude_cmd
    assert claude_cmd[claude_cmd.index("--setting-sources") + 1] == "user"
