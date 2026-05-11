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
DEFAULT_LABEL_PREFIX = "autoreview"

PR_MUTABLE_LABEL_SUFFIXES: tuple[str, ...] = (
    "draft",
    "awaiting-tests",
    "tests-failed",
    "conflict",
    "secrets-detected",
    "risk-trivial",
    "risk-low",
    "risk-medium",
    "risk-high",
    "needs-human",
    "needs-info",
    "auto-merged",
    "dryrun-would-merge",
    "error",
)

ISSUE_MUTABLE_LABEL_SUFFIXES: tuple[str, ...] = (
    "triaged",
    "needs-info",
    "needs-human",
    "area-bug",
    "area-feature",
    "area-question",
    "severity-low",
    "severity-medium",
    "severity-high",
    "duplicate-suspect",
    "error",
)

PR_LABELS: tuple[LabelSpec, ...] = (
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


def _scope_label(spec: LabelSpec, prefix: str) -> LabelSpec:
    if prefix == DEFAULT_LABEL_PREFIX:
        return spec
    base = f"{DEFAULT_LABEL_PREFIX}/"
    name = spec.name
    if name.startswith(base):
        name = f"{prefix}/{name.removeprefix(base)}"
    return LabelSpec(name, spec.color, spec.description)


def all_labels(prefix: str = DEFAULT_LABEL_PREFIX) -> tuple[LabelSpec, ...]:
    seen: dict[str, LabelSpec] = {}
    for spec in (*PR_LABELS, *ISSUE_LABELS):
        scoped = _scope_label(spec, prefix)
        seen[scoped.name] = scoped
    return tuple(seen.values())


def pr_mutable_labels(prefix: str = DEFAULT_LABEL_PREFIX) -> tuple[str, ...]:
    return tuple(f"{prefix}/{suffix}" for suffix in PR_MUTABLE_LABEL_SUFFIXES)


def issue_mutable_labels(prefix: str = DEFAULT_LABEL_PREFIX) -> tuple[str, ...]:
    return tuple(f"{prefix}/{suffix}" for suffix in ISSUE_MUTABLE_LABEL_SUFFIXES)


def reconcile_label_updates(
    *,
    current_labels: set[str],
    labels_to_add: list[str],
    labels_to_remove: list[str],
    labels_to_keep: list[str] | None = None,
    mutable_labels: tuple[str, ...],
) -> tuple[list[str], list[str]]:
    """Plan label writes: add requested labels and remove stale mutable labels."""

    requested_add = _dedupe(labels_to_add)
    add = [name for name in requested_add if name not in current_labels]
    keep_set = {*requested_add, *_dedupe(labels_to_keep or [])}
    stale = sorted((current_labels & set(mutable_labels)) - keep_set)
    remove = _dedupe([*labels_to_remove, *stale])
    remove = [name for name in remove if name not in keep_set]
    return add, remove


def _dedupe(names: list[str]) -> list[str]:
    return list(dict.fromkeys(names))


async def ensure_labels(
    client: GitHubClient,
    owner: str,
    repo: str,
    *,
    prefix: str = DEFAULT_LABEL_PREFIX,
) -> None:
    """Idempotently create/update every canonical label in the given repo."""

    for spec in all_labels(prefix):
        await client.ensure_label(owner, repo, spec.name, spec.color, spec.description)


async def sync_labels(
    client: GitHubClient,
    owner: str,
    repo: str,
    *,
    prefix: str = DEFAULT_LABEL_PREFIX,
) -> tuple[int, int]:
    """Create missing labels and patch changed colors/descriptions.

    Returns ``(created, updated)``. Unlike ``ensure_labels()``, this lists labels
    once and only writes when the repository actually needs a change.
    """

    existing = {label.name: label for label in await client.list_repo_labels(owner, repo)}
    created = 0
    updated = 0
    for spec in all_labels(prefix):
        current = existing.get(spec.name)
        if current is None:
            await client.create_label(owner, repo, spec.name, spec.color, spec.description)
            created += 1
            continue
        color = (current.color or "").lower().removeprefix("#")
        description = current.description or ""
        if color != spec.color.lower() or description != spec.description:
            await client.update_label(owner, repo, spec.name, spec.color, spec.description)
            updated += 1
    return created, updated
