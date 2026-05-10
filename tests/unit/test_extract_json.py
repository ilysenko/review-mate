"""JSON extraction from analyzer text output."""

from __future__ import annotations

from github_reviewer.analyzers.base import (
    extract_json,
    parse_issue_result,
    parse_pr_result,
)


def test_fenced_block_last_match_wins():
    text = """
First, some thoughts.

```json
{"verdict": "low", "summary": "earlier draft"}
```

After more thought:

```json
{"verdict": "trivial", "summary": "final"}
```
"""
    out = extract_json(text)
    assert out == {"verdict": "trivial", "summary": "final"}


def test_balanced_braces_when_no_fence():
    text = "thinking thinking thinking { not json } final answer { \"verdict\": \"high\", \"summary\": \"x\", \"risks\": [], \"questions\": [], \"references\": [], \"confidence\": 0.9 }"
    out = extract_json(text)
    assert out is not None
    assert out["verdict"] == "high"


def test_no_json_returns_none():
    assert extract_json("just prose") is None


def test_parse_pr_result_validates_schema():
    text = """
```json
{"verdict": "trivial", "summary": "doc", "risks": [], "questions": [], "references": [], "confidence": 0.9}
```
"""
    pr = parse_pr_result(text)
    assert pr is not None
    assert pr.verdict == "trivial"


def test_parse_pr_result_invalid_verdict_returns_none():
    text = '```json\n{"verdict": "spicy", "summary": "x"}\n```'
    assert parse_pr_result(text) is None


def test_parse_issue_result_accepts_null_summary_when_reply_exists():
    text = """
```json
{
  "category": "question",
  "severity": "low",
  "duplicate_of": null,
  "missing_info": [],
  "action": "answered",
  "suggested_reply": "This repository does not contain Nginx config.",
  "summary": null
}
```
"""
    issue = parse_issue_result(text)

    assert issue is not None
    assert issue.action == "answered"
    assert issue.summary == "This repository does not contain Nginx config."
