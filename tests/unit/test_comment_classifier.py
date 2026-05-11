from __future__ import annotations

from github_reviewer.analyzers.base import scrubbed_env
from github_reviewer.analyzers.comment_classifier import parse_comment_classification


def test_parse_comment_classification_from_fenced_json() -> None:
    result = parse_comment_classification(
        """
        noise
        ```json
        {"action":"ignore","confidence":0.94,"reason":"thanks only"}
        ```
        """
    )

    assert result is not None
    assert result.action == "ignore"
    assert result.is_actionable is False


def test_parse_comment_classification_rejects_unknown_action() -> None:
    result = parse_comment_classification(
        '```json\n{"action":"whatever","confidence":1,"reason":"x"}\n```'
    )

    assert result is None


def test_maintainer_feedback_is_not_actionable() -> None:
    result = parse_comment_classification(
        '```json\n{"action":"maintainer_feedback","confidence":0.88,"reason":"owner gave review"}\n```'
    )

    assert result is not None
    assert result.action == "maintainer_feedback"
    assert result.is_actionable is False


def test_scrubbed_env_drops_llm_api_keys(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")

    env = scrubbed_env()

    assert "OPENAI_API_KEY" not in env
    assert "ANTHROPIC_API_KEY" not in env
