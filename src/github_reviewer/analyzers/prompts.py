"""Render per-task prompts from per-project markdown templates."""

from __future__ import annotations

from string import Template

from ..github.activity import Activity
from ..github.models import Issue, IssueComment, PullRequest

REQUIRED_PR_JSON = """
At the very end of your response, emit your verdict as a JSON object inside a fenced
code block, exactly matching this shape:

```json
{
  "verdict": "trivial | low | medium | high | needs-info",
  "summary": "Markdown body for the human reviewer, posted verbatim on GitHub",
  "risks": ["bullet list of concrete risks; empty if none"],
  "questions": ["questions for the author; empty if none"],
  "references": ["file:line citations supporting your judgment"],
  "confidence": 0.0
}
```

`summary` formatting rules — these are posted **verbatim** as a GitHub PR
review comment, so make them readable:

- Multi-paragraph Markdown. Separate paragraphs with `\\n\\n` (two newlines).
- Lead with one short paragraph (≤ 3 sentences) describing what the PR does.
- Then a `**What changed**` paragraph or bullet list naming concrete files.
- Then a `**Why it matters**` paragraph covering blast radius / risk surface.
- If relevant, a `**Notes for the reviewer**` block (gotchas, follow-ups).
- Use inline code (`` `path/to/file.py:42` ``) for files and identifiers.
- Do **not** repeat content of `risks` / `questions` / `references` in
  `summary` — the renderer prints those as separate sections.
- Do **not** start with a `#` heading; the renderer adds the top-level
  heading itself. Sub-sections may use `**bold**` or `###` if needed.

Definitions:
- trivial: docs, comments, formatting, lockfile bumps with no code change.
- low: small bug fix, single-file or contained change, no API/schema impact.
- medium: multi-file change touching business logic, migrations, or public API.
- high: schema changes, security-relevant code, breaking API, semver-major bumps.
- needs-info: cannot judge without more information from the author.
"""

REQUIRED_ISSUE_JSON = """
At the very end of your response, emit your triage as a JSON object inside a fenced
code block, exactly matching this shape:

```json
{
  "category": "bug | feature | question",
  "severity": "low | medium | high",
  "duplicate_of": null,
  "missing_info": ["specific items the reporter must provide"],
  "action": "needs-info | needs-human | answered",
  "suggested_reply": "if action=answered, the English reply to post; else null",
  "summary": "Markdown body for the maintainer, posted verbatim on GitHub; always a string, never null"
}
```

`summary` formatting rules — these are posted **verbatim** to the GitHub
issue, so make them readable:

- `summary` is required for every action. For `action=answered`, a short
  maintainer-facing summary is enough, but it must still be a non-empty string.
- Multi-paragraph Markdown. Separate paragraphs with `\\n\\n` (two newlines).
- Lead with one short paragraph (≤ 3 sentences) framing the problem.
- Then a `**What the reporter is saying**` block (1-2 sentences).
- Then a `**Where the bug likely lives**` paragraph or bullet list with
  inline code refs to files / functions when you can identify them.
- Then a `**Suggested next step for the maintainer**` paragraph.
- Use inline code (`` `src/foo.py:42` ``, `` `funcName()` ``) for code refs.
- Do **not** repeat `missing_info` items in `summary` — the renderer prints
  those separately when `action=needs-info`.
- Do **not** start with a `#` heading; the renderer adds the top-level
  heading itself.
"""


def _render_comments_block(
    comments: list[IssueComment], bot_login: str
) -> tuple[str, bool]:
    """Render the trailing comment thread + report whether the bot has spoken.

    Returns (rendered_block, bot_already_asked).
    """

    if not comments:
        return "_(none)_", False
    tail = comments[-10:]
    bot_already_asked = any(
        c.user.login.lower() == bot_login.lower() for c in tail
    )
    rendered = "\n\n".join(
        f"**{c.user.login} ({c.created_at:%Y-%m-%d}):**\n{c.body or ''}"
        for c in tail
    )
    return rendered, bot_already_asked


def _render_activity_block(activities: list[Activity]) -> tuple[str, bool]:
    """Render recent normalized GitHub activity + whether marked bot activity exists."""

    if not activities:
        return "_(none)_", False
    tail = activities[-15:]
    bot_already_asked = any(a.is_bot for a in tail)
    rendered = "\n\n".join(
        f"**{a.author_login} ({a.surface}, {a.created_at:%Y-%m-%d}):**\n{a.body}"
        for a in tail
    )
    return rendered, bot_already_asked


_ANTI_SPAM_PR = """
## Repeat-comment protection (read carefully)

The PR comment thread above includes earlier turns from the bot account
(`{bot_login}`). If you see that the bot has already asked questions and the
PR author has **not** provided the answers in a subsequent comment:

- Do **not** re-ask the same questions. The author has already been pinged.
- Set `verdict` to `needs-info` with an **empty `questions[]`** array.
- In `summary`, state plainly that the PR is waiting on the author's
  response to the previous bot comment, and name the still-open questions
  inline so the maintainer can see them at a glance.

If the author **has** answered, treat the answer as part of the PR context,
update your verdict accordingly, and do not include answered questions in
`questions[]`.
"""

_ANTI_SPAM_ISSUE = """
## Repeat-comment protection (read carefully)

The comment thread above may include earlier turns from the bot account
(`{bot_login}`). If you see that the bot has already asked for missing
information and the reporter has **not** answered in a subsequent comment:

- Do **not** re-ask the same items. Set `action` to `needs-human` instead.
- In `summary`, explain that the reporter has not responded to the bot's
  previous request, list the still-missing items inline so the maintainer
  can decide whether to chase the reporter or close the issue.
- Leave `missing_info[]` empty in this case (it would otherwise be posted
  to the reporter as another duplicate question).

If the reporter **has** answered, treat the answers as part of the issue
context and proceed normally to `needs-human` or `answered`.
"""


def render_pr_prompt(
    template: str,
    risk_assessment: str,
    *,
    pr: PullRequest,
    repo_full: str,
    diff_excerpt: str,
    comments: list[IssueComment],
    bot_login: str,
    activities: list[Activity] | None = None,
) -> str:
    body = Template(template).safe_substitute(
        repo=repo_full,
        pr_number=pr.number,
        pr_title=pr.title,
        pr_body=pr.body or "",
        pr_author=pr.user.login,
        head_sha=pr.head.sha,
        base_branch=pr.base.ref,
        head_branch=pr.head.ref,
    )
    if activities is not None:
        rendered_comments, bot_already_asked = _render_activity_block(activities)
    else:
        rendered_comments, bot_already_asked = _render_comments_block(
            comments, bot_login
        )
    parts = [
        body,
        "---",
        "## Risk-assessment guidance",
        risk_assessment,
        "---",
        "## PR diff (truncated to 4 KiB-ish, full diff is in the working dir via `git diff`)",
        "```diff",
        diff_excerpt,
        "```",
        "---",
        "## Existing PR activity (most recent 15)",
        rendered_comments,
    ]
    if bot_already_asked:
        parts += ["---", _ANTI_SPAM_PR.format(bot_login=bot_login).strip()]
    parts.append(REQUIRED_PR_JSON)
    return "\n\n".join(parts)


def render_issue_prompt(
    template: str,
    *,
    issue: Issue,
    repo_full: str,
    comments: list[IssueComment],
    bot_login: str,
    activities: list[Activity] | None = None,
) -> str:
    body = Template(template).safe_substitute(
        repo=repo_full,
        issue_number=issue.number,
        issue_title=issue.title,
        issue_body=issue.body or "",
        issue_author=issue.user.login,
    )
    if activities is not None:
        rendered_comments, bot_already_asked = _render_activity_block(activities)
    else:
        rendered_comments, bot_already_asked = _render_comments_block(
            comments, bot_login
        )
    parts = [
        body,
        "---",
        "## Existing issue activity (most recent 15)",
        rendered_comments,
    ]
    if bot_already_asked:
        parts += ["---", _ANTI_SPAM_ISSUE.format(bot_login=bot_login).strip()]
    parts.append(REQUIRED_ISSUE_JSON)
    return "\n\n".join(parts)
