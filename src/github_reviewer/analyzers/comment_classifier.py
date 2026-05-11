"""Cheap CLI-based classifier for new human GitHub comments."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from ..github.activity import Activity, extract_comment_excerpt
from ..projects import CommentClassifierConfig
from .base import AnalyzerRawResult, extract_json
from .claude_runner import ClaudeAnalyzer
from .codex_runner import CodexAnalyzer

CommentAction = Literal[
    "ignore",
    "substantive",
    "answered_question",
    "requested_review",
    "reported_fix",
    "maintainer_feedback",
    "question_to_bot",
    "needs_human",
]


class CommentClassification(BaseModel):
    action: CommentAction
    confidence: float = Field(ge=0.0, le=1.0, default=0.5)
    reason: str = ""

    @property
    def is_actionable(self) -> bool:
        return self.action not in {"ignore", "maintainer_feedback"}


async def classify_comment_activity(
    *,
    config: CommentClassifierConfig,
    item_type: Literal["pr", "issue"],
    item_number: int,
    item_state: str | None,
    last_verdict: str | None,
    last_action: str | None,
    candidates: list[Activity],
    workdir: Path,
) -> tuple[CommentClassification | None, AnalyzerRawResult | None]:
    """Classify a batch of new/edited human comments using Codex/Claude CLI."""

    if not candidates:
        return CommentClassification(action="ignore", confidence=1.0, reason="no candidates"), None
    if not config.enabled:
        return (
            CommentClassification(
                action="substantive",
                confidence=1.0,
                reason="comment classifier disabled; preserving legacy behavior",
            ),
            None,
        )

    prompt = _render_prompt(
        item_type=item_type,
        item_number=item_number,
        item_state=item_state,
        last_verdict=last_verdict,
        last_action=last_action,
        candidates=candidates,
    )

    order = [config.primary]
    if config.fallback != "none" and config.fallback not in order:
        order.append(config.fallback)

    last_raw: AnalyzerRawResult | None = None
    for name in order:
        analyzer, timeout_s = _build_analyzer(name, config)
        raw = await analyzer.run(prompt, workdir, timeout_s=timeout_s)
        last_raw = raw
        if raw.error:
            continue
        parsed = parse_comment_classification(raw.raw_text)
        if parsed is not None:
            return parsed, raw
    return None, last_raw


def parse_comment_classification(text: str) -> CommentClassification | None:
    obj = extract_json(text)
    if obj is None:
        return None
    try:
        return CommentClassification.model_validate(obj)
    except ValidationError:
        return None


def _build_analyzer(
    name: Literal["codex", "claude"], config: CommentClassifierConfig
) -> tuple[CodexAnalyzer | ClaudeAnalyzer, int]:
    if name == "codex":
        spec = config.codex
        return (
            CodexAnalyzer(
                model=spec.model,
                reasoning_effort=spec.reasoning_effort,
            ),
            spec.timeout_s,
        )
    spec = config.claude
    return (
        ClaudeAnalyzer(
            model=spec.model,
            effort=spec.effort,
            max_turns=3,
        ),
        spec.timeout_s,
    )


def _render_prompt(
    *,
    item_type: Literal["pr", "issue"],
    item_number: int,
    item_state: str | None,
    last_verdict: str | None,
    last_action: str | None,
    candidates: list[Activity],
) -> str:
    payload = {
        "item_type": item_type,
        "item_number": item_number,
        "current_bot_state": item_state,
        "last_verdict": last_verdict,
        "last_action": last_action,
        "comments": [
            {
                "id": c.fingerprint_part,
                "surface": c.surface,
                "author": c.author_login,
                "author_association": c.author_association,
                "is_maintainer_like": c.is_maintainer_like,
                "review_state": c.review_state,
                "created_at": c.created_at.isoformat(),
                "updated_at": (c.updated_at or c.created_at).isoformat(),
                "body": extract_comment_excerpt(c.body),
            }
            for c in candidates
        ],
    }
    return (
        "You classify whether new human GitHub comments should trigger an "
        "automated bot rerun.\n\n"
        "Return ONLY a fenced JSON object matching this schema:\n"
        "```json\n"
        "{\n"
        '  "action": "ignore | substantive | answered_question | requested_review | reported_fix | maintainer_feedback | question_to_bot | needs_human",\n'
        '  "confidence": 0.0,\n'
        '  "reason": "short reason"\n'
        "}\n"
        "```\n\n"
        "Use action=ignore for acknowledgements, thanks, ok/понял, vague future "
        "intent, jokes, nonsense, or 'fixed/done' with no concrete technical "
        "details and no explicit rerun request.\n"
        "Use requested_review for '/review', 'please review again', or an "
        "explicit rerun request.\n"
        "Use maintainer_feedback when a maintainer-like human is already giving "
        "the author/reporter concrete change requests or review feedback, and "
        "there is no explicit request for the bot to rerun.\n"
        "Use answered_question when the author/reporter provides information "
        "that appears to answer a previous bot question.\n"
        "Use substantive for new technical information that could change the "
        "bot's decision.\n"
        "Use question_to_bot when the human asks a real question the bot should "
        "answer.\n"
        "Use needs_human for abuse, policy/legal/security uncertainty, or "
        "anything a maintainer should handle manually.\n\n"
        "Context JSON:\n"
        f"```json\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n```"
    )
