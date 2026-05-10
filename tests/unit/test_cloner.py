from __future__ import annotations

import base64
from pathlib import Path

from github_reviewer.workspace.cloner import Cloner, _git_auth_env


def test_reference_dir_is_deterministic(tmp_path: Path) -> None:
    cloner = Cloner(tmp_path / "worktrees", tmp_path / "reference-repos")

    assert cloner.reference_dir("owner/repo") == (
        tmp_path / "reference-repos" / "owner__repo"
    )


def test_git_auth_env_does_not_embed_token_in_remote_url() -> None:
    env = _git_auth_env("ghp_secret")

    assert env is not None
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    encoded = base64.b64encode(b"x-access-token:ghp_secret").decode()
    assert env["GIT_CONFIG_VALUE_0"] == f"Authorization: Basic {encoded}"
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_git_auth_env_disables_prompts_without_token() -> None:
    env = _git_auth_env(None)

    assert env is not None
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ASKPASS"] == "/bin/true"
    assert "GIT_CONFIG_COUNT" not in env
