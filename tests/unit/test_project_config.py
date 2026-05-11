from __future__ import annotations

import pytest
from pydantic import ValidationError

from github_reviewer.projects import ProjectConfig


def test_project_config_parses_github_https_url() -> None:
    cfg = ProjectConfig.model_validate(
        {
            "name": "repo",
            "repo": "https://github.com/owner/repo.git",
        }
    )

    assert cfg.repo_full_name == "owner/repo"
    assert cfg.owner == "owner"
    assert cfg.repo_name == "repo"
    assert cfg.clone_url == "https://github.com/owner/repo.git"


def test_project_config_rejects_owner_slash_repo_short_form() -> None:
    with pytest.raises(ValidationError):
        ProjectConfig.model_validate({"name": "repo", "repo": "owner/repo"})


def test_project_config_normalizes_url_without_dot_git() -> None:
    cfg = ProjectConfig.model_validate(
        {
            "name": "repo",
            "repo": "https://github.com/owner/repo",
        }
    )

    assert cfg.repo_full_name == "owner/repo"
    assert cfg.clone_url == "https://github.com/owner/repo.git"


def test_project_config_has_cli_comment_classifier_defaults() -> None:
    cfg = ProjectConfig.model_validate(
        {
            "name": "repo",
            "repo": "https://github.com/owner/repo.git",
        }
    )

    assert cfg.comment_classifier.enabled is True
    assert cfg.comment_classifier.primary == "codex"
    assert cfg.comment_classifier.codex.model == "gpt-5.4-mini"
    assert cfg.comment_classifier.codex.reasoning_effort == "low"
    assert cfg.comment_classifier.fallback == "claude"


def test_project_config_has_outbound_guard_defaults() -> None:
    cfg = ProjectConfig.model_validate(
        {
            "name": "repo",
            "repo": "https://github.com/owner/repo.git",
        }
    )

    assert cfg.outbound_guard.enabled is True
    assert cfg.outbound_guard.fail_closed is True
    assert cfg.outbound_guard.claude.model == "claude-sonnet-4-6"
    assert cfg.outbound_guard.claude.effort == "low"
