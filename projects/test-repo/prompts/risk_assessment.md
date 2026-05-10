## Risk bands for `tasks-api` (FastAPI sandbox)

These bands are tuned to a deliberately small project. Tie-break **upward** — the bot prefers a false positive on caution over an incorrect auto-merge.

### trivial

Purely textual changes that cannot break runtime behavior or CI:

- typos, comments, docstrings inside source files
- `README.md` edits
- adding/correcting a comment in `pyproject.toml`
- whitespace-only diffs that ruff would have produced anyway (`ruff format` no-op)
- `.gitignore` additions for new ignored artifacts

A trivial PR should not need new tests and should not introduce any new identifier in the diff.

### low

Small, contained, low-blast-radius change with tests already covering it (or that adds the test itself):

- a new GET-style endpoint that follows the existing `StoreDep` pattern, with a happy-path test and at least one error-path test in `tests/test_tasks.py`
- a new optional Pydantic field on `Task` / `TaskBase` with a default that doesn't change existing behavior, plus a test asserting the default
- a non-breaking ruff rule tweak (e.g., enabling a new warning category) that lands clean
- adding a dev-dep in `[project.optional-dependencies] dev` (e.g., a coverage tool) that doesn't change CI's gate
- a regression test for an already-fixed bug (test-only PR)
- pinning an existing dependency's lower bound

### medium

Non-trivial change that needs a human review:

- any rename / removal / type-change on an existing field in `app/models.py` (boundary contract change)
- changing a status code or response envelope in `app/routers/tasks.py`
- a new mutating endpoint (POST/PUT/PATCH/DELETE) — gets one band higher than read-only ones because validation + tests must be tighter
- changes to `app/storage.py` that alter locking, iteration, or the singleton/`get_store` behavior
- adding a new runtime dependency in `pyproject.toml`
- a new ruff `[tool.ruff.lint] ignore` (silencing rather than fixing)
- a `[tool.pytest.ini_options]` change that affects test selection or markers
- switching to `datetime.utcnow()` or any naive-datetime helper (timezone-correctness regression)

### high

Load-bearing or breaking change that demands extra eyes and almost certainly should not auto-merge:

- any change to `.github/workflows/ci.yml` (the gate itself)
- replacing the in-memory store with a real database, an async-IO model, or any persistence layer
- removing a test or a whole test file without replacement (regression-coverage loss)
- a semver-major bump on `fastapi`, `pydantic`, or `uvicorn`
- introducing authentication, authorization, or any user-supplied-secret handling
- combining a fix with an unrelated refactor in the same diff (scope creep — recurring rejection reason)
- editing `app/storage.py` to drop `self._lock` or to return internal state by reference
- changes that bypass the `Depends(get_store)` indirection (importing the singleton directly into a handler — breaks test isolation)

### needs-info

Use when you cannot judge risk without information from the author:

- the PR description does not explain what changed or why
- the PR claims to fix a bug but the diff has no associated test
- a `pyproject.toml` dep change without a justification line in the PR body
- a Pydantic schema change that could be either a rename or a delete-and-add — author intent ambiguous
- the PR's behavior would depend on environment (Python version, ASGI server) and the description doesn't say which it was tested under

Put the specific question(s) in `questions[]`.

## Tie-breaking heuristics specific to this repo

- A PR that touches `app/models.py` and does **not** touch `tests/test_tasks.py` → at minimum **medium** with a question about why no test moved.
- A PR that adds a runtime dep in `pyproject.toml` → at minimum **medium**, even if the calling code looks innocuous.
- A PR that touches `.github/workflows/ci.yml` and any other file in the same diff → split-recommendation in `risks[]` and at least **high**.
- A PR that deletes a test → **high** unless the same diff documents *why* the assertion no longer applies.
- A PR by a first-time contributor (`pr_author_association: NONE | FIRST_TIMER | FIRST_TIME_CONTRIBUTOR`) on `app/storage.py`, `pyproject.toml`, or `.github/workflows/*` → never auto-merge regardless of risk band; bot raises to needs-human.

## Things the bot will do with each verdict

- trivial / low + green CI + not a fork + no CODEOWNERS hit + no first-time contributor on sensitive paths → may auto-merge (per `project.yaml: risk_levels_for_automerge`).
- medium / high → labeled `autoreview/needs-human` and your review is posted to the PR.
- needs-info → your `questions[]` are posted to the PR author as a comment.

Be candid. The maintainer reads your `summary`, `risks`, and `questions` fields verbatim.
