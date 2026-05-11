"""Shared comment-activity gate for PRs and issues."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..analyzers.comment_classifier import (
    CommentClassification,
    classify_comment_activity,
)
from ..github.activity import (
    Activity,
    cursor_actionable_parts,
    human_fingerprint_parts,
    new_or_updated_human_activities,
)
from ..state.repository import ItemRecord
from ..ui.events import CommentGateFinished, CommentGateStarted, LogLine
from .context import WorkerContext


@dataclass(frozen=True)
class CommentGateResult:
    actionable_parts: list[str]
    candidates: list[Activity]
    classification: CommentClassification | None
    classifier_error: str | None = None

    @property
    def consumed_human_activity(self) -> bool:
        return bool(self.candidates)


def is_maintainer_feedback_handoff(
    prior: ItemRecord | None,
    input_fingerprint: str,
    result: CommentGateResult,
) -> bool:
    """True when a maintainer already handled unchanged input publicly."""

    classification = result.classification
    return (
        prior is not None
        and prior.state not in {"error", "running"}
        and prior.last_input_fingerprint == input_fingerprint
        and classification is not None
        and classification.action == "maintainer_feedback"
        and any(candidate.is_maintainer_like for candidate in result.candidates)
        and not _contains_explicit_review_request(result.candidates)
    )


async def evaluate_comment_gate(
    ctx: WorkerContext,
    *,
    item_type: Literal["pr", "issue"],
    item_number: int,
    prior: ItemRecord | None,
    activities: list[Activity],
    workdir: Path,
) -> CommentGateResult:
    """Return which human activity should affect the item fingerprint."""

    if prior is None:
        return CommentGateResult(
            actionable_parts=human_fingerprint_parts(activities),
            candidates=[],
            classification=None,
        )

    candidates = new_or_updated_human_activities(
        activities,
        cursor_json=prior.last_activity_cursor_json,
        last_processed_at=prior.last_processed_at,
    )
    historical = _historical_actionable_parts(activities, candidates, prior)
    if not candidates:
        return CommentGateResult(
            actionable_parts=historical,
            candidates=[],
            classification=None,
        )

    await ctx.bus.emit(
        CommentGateStarted(
            project=ctx.project.config.name,
            item_type=item_type,
            number=item_number,
            candidates_count=len(candidates),
        )
    )
    classification, raw = await classify_comment_activity(
        config=ctx.project.config.comment_classifier,
        item_type=item_type,
        item_number=item_number,
        item_state=prior.state,
        last_verdict=prior.last_verdict,
        last_action=prior.last_action,
        candidates=candidates,
        workdir=workdir,
    )
    candidate_parts = [activity.fingerprint_part for activity in candidates]
    if classification is None:
        detail = raw.error if raw and raw.error else "classifier returned no parseable JSON"
        await ctx.bus.emit(
            CommentGateFinished(
                project=ctx.project.config.name,
                item_type=item_type,
                number=item_number,
                candidates_count=len(candidates),
                action=None,
                confidence=None,
                reason=detail,
                analyzer=raw.name if raw else None,
                error=detail,
            )
        )
        await ctx.bus.emit(
            LogLine(
                level="WARNING",
                message=(
                    f"[{ctx.project.config.name}] {item_type} #{item_number} "
                    f"comment classifier failed; suppressing comment-only rerun: {detail}"
                ),
            )
        )
        await ctx.repo.record_action(
            ctx.run_id,
            ctx.project.config.name,
            item_type,
            item_number,
            "comment_classifier_error",
            {"candidates": candidate_parts, "error": detail},
        )
        return CommentGateResult(
            actionable_parts=historical,
            candidates=candidates,
            classification=None,
            classifier_error=detail,
        )

    classification = _normalize_classification(classification, candidates)
    actionable = candidate_parts if classification.is_actionable else []
    await ctx.repo.record_action(
        ctx.run_id,
        ctx.project.config.name,
        item_type,
        item_number,
        "comment_classifier",
        {
            "action": classification.action,
            "confidence": classification.confidence,
            "reason": classification.reason,
            "candidates": candidate_parts,
            "actionable": actionable,
        },
    )
    await ctx.bus.emit(
        CommentGateFinished(
            project=ctx.project.config.name,
            item_type=item_type,
            number=item_number,
            candidates_count=len(candidates),
            action=classification.action,
            confidence=classification.confidence,
            reason=classification.reason,
            analyzer=raw.name if raw else None,
        )
    )
    level = "INFO" if classification.is_actionable else "DEBUG"
    await ctx.bus.emit(
        LogLine(
            level=level,
            message=(
                f"[{ctx.project.config.name}] {item_type} #{item_number} "
                f"comment classifier: {classification.action} "
                f"({classification.confidence:.2f})"
            ),
        )
    )
    return CommentGateResult(
        actionable_parts=sorted({*historical, *actionable}),
        candidates=candidates,
        classification=classification,
    )


def _historical_actionable_parts(
    activities: list[Activity],
    candidates: list[Activity],
    prior: ItemRecord,
) -> list[str]:
    stored = cursor_actionable_parts(prior.last_activity_cursor_json)
    if stored is not None:
        existing = set(human_fingerprint_parts(activities))
        return sorted(part for part in stored if part in existing)

    # Migration path for rows written before actionable_parts existed: treat
    # previous human activity as actionable, but let new candidate comments be
    # classified before they affect the fingerprint.
    candidate_parts = {activity.fingerprint_part for activity in candidates}
    return sorted(
        part for part in human_fingerprint_parts(activities) if part not in candidate_parts
    )


def _normalize_classification(
    classification: CommentClassification,
    candidates: list[Activity],
) -> CommentClassification:
    if (
        classification.action in {"ignore", "maintainer_feedback"}
        and _contains_explicit_review_request(candidates)
    ):
        return CommentClassification(
            action="requested_review",
            confidence=max(classification.confidence, 0.9),
            reason="explicit review request overrides silent handoff",
        )
    if classification.action == "maintainer_feedback" and not any(
        candidate.is_maintainer_like for candidate in candidates
    ):
        return CommentClassification(
            action="substantive",
            confidence=max(classification.confidence, 0.8),
            reason="non-maintainer feedback remains actionable",
        )
    return classification


def _contains_explicit_review_request(candidates: list[Activity]) -> bool:
    needles = (
        "/review",
        "please review again",
        "review again",
        "rerun review",
        "re-run review",
    )
    return any(
        any(needle in candidate.body.lower() for needle in needles)
        for candidate in candidates
    )
