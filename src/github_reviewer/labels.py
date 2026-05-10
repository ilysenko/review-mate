"""Canonical label set + idempotent ensure_labels()."""

from __future__ import annotations

from dataclasses import dataclass

from .github.client import GitHubClient


@dataclass(frozen=True)
class LabelSpec:
    name: str
    color: str
    description: str


# Hex without '#'. Categories share a hue; severities + risks ramp.
PR_LABELS: tuple[LabelSpec, ...] = (
    LabelSpec("autoreview/queued",          "ededed", "Bot has queued this PR for analysis"),
    LabelSpec("autoreview/in-progress",     "fbca04", "Bot is currently analyzing this PR (cosmetic only)"),
    LabelSpec("autoreview/draft",           "c5def5", "Bot skipped: PR is in draft state"),
    LabelSpec("autoreview/awaiting-tests",  "fbca04", "Waiting for CI to complete before review"),
    LabelSpec("autoreview/tests-failed",    "d93f0b", "CI failed on this PR; bot will not review until green"),
    LabelSpec("autoreview/conflict",        "d93f0b", "PR has merge conflicts or needs rebase"),
    LabelSpec("autoreview/fork",            "c5def5", "PR is from a fork; auto-merge disabled by safety policy"),
    LabelSpec("autoreview/secrets-detected","b60205", "Bot found likely secrets in the diff; needs human"),
    LabelSpec("autoreview/risk-trivial",    "0e8a16", "Bot judged risk as trivial (docs/typos/format)"),
    LabelSpec("autoreview/risk-low",        "98d362", "Bot judged risk as low (small, contained change)"),
    LabelSpec("autoreview/risk-medium",     "fbca04", "Bot judged risk as medium; human review advised"),
    LabelSpec("autoreview/risk-high",       "d93f0b", "Bot judged risk as high; human review required"),
    LabelSpec("autoreview/needs-human",     "b60205", "Bot needs a human to review this PR"),
    LabelSpec("autoreview/needs-info",      "1d76db", "Bot asked the author for more information"),
    LabelSpec("autoreview/auto-merged",     "5319e7", "Bot auto-merged this PR"),
    LabelSpec("autoreview/dryrun-would-merge", "8a2be2", "Dry-run: bot would have auto-merged"),
    LabelSpec("autoreview/stale",           "ededed", "PR has had no activity for a long time"),
    LabelSpec("autoreview/skip",            "ededed", "Manual marker: bot will ignore this PR"),
    LabelSpec("autoreview/error",           "b60205", "Bot errored on the last analysis attempt"),
)

ISSUE_LABELS: tuple[LabelSpec, ...] = (
    LabelSpec("autoreview/triaged",          "0e8a16", "Bot has triaged this issue"),
    LabelSpec("autoreview/needs-info",       "1d76db", "Bot asked the reporter for more information"),
    LabelSpec("autoreview/needs-human",      "b60205", "Bot needs a human to review this issue"),
    LabelSpec("autoreview/area-bug",         "d73a4a", "Bot classified this as a bug report"),
    LabelSpec("autoreview/area-feature",     "a2eeef", "Bot classified this as a feature request"),
    LabelSpec("autoreview/area-question",    "d876e3", "Bot classified this as a usage question"),
    LabelSpec("autoreview/severity-low",     "98d362", "Bot judged severity as low"),
    LabelSpec("autoreview/severity-medium",  "fbca04", "Bot judged severity as medium"),
    LabelSpec("autoreview/severity-high",    "d93f0b", "Bot judged severity as high"),
    LabelSpec("autoreview/duplicate-suspect","ededed", "Bot suspects this is a duplicate of another issue"),
    LabelSpec("autoreview/skip",             "ededed", "Manual marker: bot will ignore this issue"),
    LabelSpec("autoreview/error",            "b60205", "Bot errored on the last triage attempt"),
)


def all_labels() -> tuple[LabelSpec, ...]:
    seen: dict[str, LabelSpec] = {}
    for spec in (*PR_LABELS, *ISSUE_LABELS):
        seen[spec.name] = spec
    return tuple(seen.values())


async def ensure_labels(client: GitHubClient, owner: str, repo: str) -> None:
    """Idempotently create/update every canonical label in the given repo."""

    for spec in all_labels():
        await client.ensure_label(owner, repo, spec.name, spec.color, spec.description)
