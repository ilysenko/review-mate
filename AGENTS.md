# AGENTS Documentation

## Overview

`github-reviewer` is an **hourly-cron auto-reviewer for GitHub Pull Requests
and Issues**. It is a containerised Python service that, on every tick, fans
out across configured repositories, fetches open PRs/issues, runs **two
agentic CLIs in parallel** — **Claude Code** (`claude --print`) and **OpenAI
Codex** (`codex exec`) — inside a fresh ephemeral clone of the PR head, then
merges their structured verdicts and acts on the GitHub side (label, comment,
review, optionally auto-merge).

Key design points:

- **No LLM API keys.** Both CLIs authenticate via existing **Claude Pro /
  Codex Pro** OAuth tokens, copied from the host into an isolated bot `HOME`
  at `./data/bot-home/` by `make sync-auth`. This keeps the bot's CLI history
  out of the developer's personal one.
- **Codex's verdict drives the action; Claude is a second opinion.** If the
  two analyzers disagree by **≥ 2 risk bands**, the item is auto-escalated to
  `autoreview/needs-human`.
- **State lives in SQLite** (`data/reviewer.db`); GitHub labels mirror state
  on the issue/PR for human visibility.
- **Repositories are always cloned by the bot.** Project configs use a full
  GitHub HTTPS clone URL such as `repo: https://github.com/owner/repo.git`;
  managed reference checkouts live in `data/reference-repos/`.
- **Safety first:** gitleaks pre-scans every diff; raw diffs with secret hits
  are never sent to analyzers. Subprocesses run with `GITHUB_TOKEN` scrubbed
  from env, so the agents physically cannot push or call the GitHub API as
  the bot. PRs from forks and PRs touching `CODEOWNERS` paths never
  auto-merge. `dry_run: true` is the default.
- **Budget circuit breaker** caps per-tick API calls and per-tick / per-day
  tokens; exceeding any cap halts the rest of the run gracefully.

## Architecture

### Top-level flow

```
supercronic ── cron ──> python -m github_reviewer run --mode={full|fasttick}
                              │
                              ▼
                  cli.py::run ──> orchestrator.run
                                       │
            ┌──────────────────────────┼──────────────────────────┐
            ▼                          ▼                          ▼
    load_all_projects()        Budget + EventBus           init_db (SQLite)
       (projects/*.yaml)         (per-tick guard)
                                       │
                                       ▼
                         per-project Semaphore fan-out
                                       │
            ┌──────────────────────────┼──────────────────────────┐
            ▼                                                     ▼
       open PRs                                              open issues
            │                                                     │
            ▼                                                     ▼
   workers/pr_worker.process_pr                  workers/issue_worker.process_issue
            │                                                     │
            ▼                                                     ▼
   normalize GitHub activity + parse hidden markers
            │
            ▼
   compute input fingerprint ──(same fingerprint: no-op or grace escalation)
            │
            ▼
   pre-analysis gate ──(may short-circuit:                pre-analysis gate
                        draft / fork / CI red /
                        secrets / CODEOWNERS / …)
            │
            ▼
   workspace/cloner.ensure_reference_repo
            │
            ▼
   workspace/cloner.clone_pr   (cheap `--shared` clone from managed reference)
            │
            ▼
   analyzers/prompts.render_pr_prompt   ← per-project markdown templates
            │
            ▼
   asyncio.gather(
     ClaudeAnalyzer.run(prompt, workdir),
     CodexAnalyzer.run (prompt, workdir),
   )                              ← run in parallel inside the clone
            │
            ▼
   parse_pr_result → analyzers/merger.merge_pr_reports
            │
            ▼
   decisions/pr.decide_after_analysis  →  PRAction
            │
            ▼
   outbox_actions idempotency guard
            │
            ▼
   pr_worker executes the action against GitHub
   (labels / comment / review / merge / dispatch / approve)
            │
            ▼
   state/repository persists item state + outbox + outputs + actions log
```

The same pattern applies to issues with a reduced ladder (no clone, no diff,
no merge; only labels/comments).

### Concurrency

- `asyncio.Semaphore(max_parallel_projects)` for projects.
- Inside each project, `asyncio.Semaphore(max_parallel_items_per_project)`
  for items.
- A row-level **DB lock** (`items.state == 'running'`) prevents two
  ticks from racing on the same item across runs; stale locks reclaim after
  `item_lock_stale_after_s`.
- Every bot-authored GitHub comment/review carries a hidden
  `github-reviewer:v1` marker. Human activity is detected by marker absence,
  not by GitHub login, so the bot can share an account with the operator
  without ignoring same-account human replies.
- Outbound comments/reviews go through an SQLite `outbox_actions` table keyed
  by item + action + input fingerprint; repeated ticks recover existing
  markers instead of posting duplicates.

### Modes

- **`full`** — hourly tick: list all open PRs + issues, run analyzers,
  decide, act.
- **`fasttick`** — 5-minute tick: re-poll only items in
  `awaiting_tests` / `tests_failed` to react quickly when CI completes.
  Analyzers don't run unless CI just turned green.
- **`once`** — one-shot interactive run with a Rich live UI; same logic as
  `full`.

### Configuration layers

| Layer            | Source                                  | What lives there                                                |
|------------------|-----------------------------------------|-----------------------------------------------------------------|
| Process env      | `.env` + container env                  | `GITHUB_TOKEN`, `GITHUB_BOT_LOGIN`, `LOG_LEVEL`, paths          |
| Global runtime   | `config/config.yaml`                    | `dry_run`, concurrency, budgets, cron schedules                 |
| Per-project      | `projects/<name>/project.yaml`          | GitHub HTTPS repo URL, merge policy, risk bands, models          |
| Per-project text | `projects/<name>/prompts/*.md`          | prompt templates for the two agentic CLIs                       |

Settings are loaded by `pydantic-settings` (`settings.py`) for env vars and
plain `pyyaml` + `pydantic` for YAML.

## Agents & Modules

### The two AI agents

These are **external CLI binaries** invoked as subprocesses from the
container; the Python code here is the orchestrator.

| Agent      | Binary    | Wrapper file                       | Auth source (inside container)                  |
|------------|-----------|------------------------------------|-------------------------------------------------|
| Claude     | `claude`  | `analyzers/claude_runner.py`       | `$HOME/.claude/.credentials.json` (Claude Pro)  |
| Codex      | `codex`   | `analyzers/codex_runner.py`        | `$HOME/.codex/auth.json` (Codex Pro)            |

Both wrappers implement the `Analyzer` protocol from `analyzers/base.py`:

```python
class Analyzer(Protocol):
    name: str
    async def run(
        self, prompt: str, workdir: Path, *, timeout_s: int
    ) -> AnalyzerRawResult: ...
```

Both pass the prompt that includes a strict "emit JSON in a fenced block at
the end" instruction; `analyzers/base.extract_json` parses the last fenced
JSON object and validates it against `PRAnalyzerResult` /
`IssueAnalyzerResult` Pydantic schemas.

### Per-project prompt agents (Markdown templates)

Each project under `projects/<name>/prompts/` ships five Markdown files,
treated as agent role specs and rendered with `string.Template` substitution
(`${repo}`, `${pr_number}`, `${pr_title}`, …) by `analyzers/prompts.py`:

| Prompt file              | Purpose                                                                                  |
|--------------------------|------------------------------------------------------------------------------------------|
| `pr_review.md`           | PR-reviewer system prompt; produces a structured verdict in `trivial..high\|needs-info`. |
| `risk_assessment.md`     | Definition of risk bands; appended to the PR prompt as guidance.                         |
| `issue_triage.md`        | Issue-triage prompt; produces `category / severity / action / suggested_reply / …`.      |
| `contributor_comment.md` | Informational tone-guide for author-facing comments (currently not auto-injected).       |
| `maintainer_comment.md`  | Informational tone-guide for maintainer-facing comments.                                 |

`projects/_example/` is the canonical scaffold; copy it and edit
`project.yaml` plus the prompts to onboard a new repo.

### Python modules

#### `src/github_reviewer/`

| Module               | Responsibility                                                                                                        |
|----------------------|-----------------------------------------------------------------------------------------------------------------------|
| `__init__.py`        | Package version (`0.1.0`).                                                                                            |
| `__main__.py`        | `python -m github_reviewer` entry point → `cli.main`.                                                                 |
| `cli.py`             | Click CLI: `run` (with `--mode`, `--dry-run`), `ensure-labels`, `status`. Bootstraps logging + bus + asyncio loop.    |
| `orchestrator.py`    | Top-level run loop: load projects, gather PR + issue tasks under semaphores, emit run-lifecycle events.               |
| `settings.py`        | `pydantic_settings` envs (`GITHUB_TOKEN`, paths, log level) + `GlobalConfig` loaded from `config/config.yaml`.        |
| `projects.py`        | Loads each `projects/<name>/project.yaml` → `ProjectConfig`, plus the five prompt Markdowns into a frozen `Prompts`.  |
| `budget.py`          | Thread-safe per-tick + per-day budget tracker with circuit breaker; tripped state halts further work.                 |
| `labels.py`          | Canonical `autoreview/*` label set (PR + issue) + idempotent `ensure_labels(client, owner, repo)`.                    |
| `logging_setup.py`   | Rich-handler stdlib logging + `BusHandler` so log lines appear in the live UI.                                        |

#### `src/github_reviewer/analyzers/`

| File              | Responsibility                                                                                                       |
|-------------------|----------------------------------------------------------------------------------------------------------------------|
| `base.py`         | `Analyzer` protocol, `AnalyzerRawResult`, `PRAnalyzerResult` / `IssueAnalyzerResult` schemas, `extract_json`, `run_subprocess` helper, `scrubbed_env` (drops GitHub tokens). |
| `claude_runner.py`| Runs `claude --print --permission-mode bypassPermissions --max-turns 30 [--model …]`, prompt fed via stdin.          |
| `codex_runner.py` | Runs `codex exec --skip-git-repo-check --cd <workdir> [--model …] <prompt>`.                                         |
| `prompts.py`      | `render_pr_prompt` / `render_issue_prompt` — `Template.safe_substitute` + appends `REQUIRED_PR_JSON` / `REQUIRED_ISSUE_JSON` schema reminder. |
| `merger.py`       | Reconciles two reports: Codex wins; ≥ 2 risk-band gap flips `divergence_escalated → needs-human`.                    |

#### `src/github_reviewer/decisions/`

Pure functions: input → typed `*Action` dataclass. The worker executes; the
decision module never calls GitHub.

| File         | Responsibility                                                                                                |
|--------------|---------------------------------------------------------------------------------------------------------------|
| `pr.py`      | PR decision ladder: `pre_analysis_gate` (draft/fork/secrets/CI/conflict/CODEOWNERS), `decide_after_analysis` → `PRAction` (labels/review/merge/comment/workflow-dispatch/approve). |
| `issue.py`   | Issue triage decision ladder → `IssueAction`.                                                                 |

#### `src/github_reviewer/workers/`

| File              | Responsibility                                                                                                     |
|-------------------|--------------------------------------------------------------------------------------------------------------------|
| `context.py`      | `WorkerContext` dataclass: handles to settings, repo (DB), gh client, cloner, project, analyzers, bus, run_id.     |
| `pr_worker.py`    | End-to-end PR processing: lock → pre-gate → clone → render prompt → run analyzers in parallel → merge → decide → execute → persist → emit events. |
| `issue_worker.py` | End-to-end issue processing (no clone, no diff): pre-gate → render prompt → run analyzers → merge → decide → execute → persist. |

#### `src/github_reviewer/github/`

| File         | Responsibility                                                                                            |
|--------------|-----------------------------------------------------------------------------------------------------------|
| `activity.py`| Normalizes issue/PR activity, parses hidden bot markers, computes input fingerprints and idempotency keys. |
| `auth.py`    | `GitHubAuth` protocol; `PATAuth` for the bot PAT today. Designed so a GitHub App auth can drop in later.  |
| `client.py`  | Async REST client over `httpx` with rate-limit-aware retry/backoff; counts every call into the budget.   |
| `models.py`  | Loose Pydantic models (`extra=ignore`) for PRs, issues, comments, reviews, checks, workflow runs, etc. |

#### `src/github_reviewer/state/`

| File              | Responsibility                                                                                                |
|-------------------|---------------------------------------------------------------------------------------------------------------|
| `db.py`           | `aiosqlite` connection helpers, clean schema (`items`, `item_events`, `outbox_actions`, runs, analyzer outputs, actions log, budget ledger), WAL pragma, version stamp. |
| `repository.py`   | DAO over the schema: lock acquire/release, item state transitions, outbox writes, run lifecycle, budget ledger writes. |

#### `src/github_reviewer/workspace/`

| File          | Responsibility                                                                                                       |
|---------------|----------------------------------------------------------------------------------------------------------------------|
| `cloner.py`   | `Cloner` creates/updates managed reference repos in `data/reference-repos/`, makes per-PR ephemeral clones at `data/worktrees/<repo>/<num>-<sha7>/`, fetches PR heads, checks out detached, LRU-evicts old clones (5 GiB cap). |
| `secrets.py`  | Pre-prompt `gitleaks` scan + regex-based redaction patterns for AWS keys, GitHub PATs, OpenAI / Anthropic keys, bearer tokens, PEM private keys. |

#### `src/github_reviewer/ui/`

| File         | Responsibility                                                                                            |
|--------------|-----------------------------------------------------------------------------------------------------------|
| `events.py`  | Event dataclasses (`RunStarted`, `ItemStarted`, `AnalyzerFinished`, `BudgetUpdated`, `LogLine`, …), `EventBus`, `RunState` aggregate. |
| `display.py` | Two backends: full Rich `Live` UI for TTY (`run --mode=once`); compact log streamer for cron / non-TTY.   |
| `widgets.py` | Rich tables / panels for the live UI (project rows, recent actions, budget bar, log tail).                |

### Tests (`tests/unit/`)

| File                         | Coverage                                                                  |
|------------------------------|---------------------------------------------------------------------------|
| `test_activity_markers.py`   | Hidden marker behavior, same-login human detection, idempotency keys. |
| `test_cloner.py`             | Managed reference path + git auth env behavior.                           |
| `test_decisions_pr.py`       | PR decision ladder gates and post-analysis branching.                     |
| `test_extract_json.py`       | JSON extraction from messy CLI output (fenced + brace-balanced fallback). |
| `test_fingerprints.py`       | Input fingerprint stability around bot-owned labels.                      |
| `test_merger.py`             | Codex/Claude reconciliation + divergence escalation.                      |
| `test_outbound.py`           | Outbox adoption of hidden-marker bot comments.                            |
| `test_project_config.py`     | GitHub HTTPS repo URL project config.                                     |
| `test_repository_lock.py`    | DB-level item lock acquire / stale reclaim + outbox retry.                |

Run: `make test` (= `uv run pytest tests/unit -q`).

## Operational Surface

### Make targets

| Target            | Effect                                                                                  |
|-------------------|-----------------------------------------------------------------------------------------|
| `make sync-auth`  | Copy host `~/.claude/.credentials.json` + `~/.codex/auth.json` into `./data/bot-home/`. |
| `make build`      | `docker compose build`.                                                                 |
| `make up`         | `docker compose up -d --build` — rebuilds current code and starts supercronic ticks.    |
| `make down`       | Stop the container.                                                                     |
| `make logs`       | Tail container logs.                                                                    |
| `make run-once`   | Interactive single-tick run with the full Rich live UI.                                 |
| `make watch`      | Foreground watch loop with the Rich live UI (`WATCH_INTERVAL=...`).                     |
| `make auth-doctor`| Verify both CLIs work inside the container.                                             |
| `make test`       | `uv run pytest tests/unit -q`.                                                          |
| `make lint`       | `uv run ruff check src tests`.                                                          |

### CLI subcommands

```
github-reviewer run --mode=full        # full hourly tick
github-reviewer run --mode=fasttick    # cheap re-poll of awaiting_tests items
github-reviewer run --mode=once        # one-shot, Rich live UI
github-reviewer run --mode=watch       # foreground loop with Rich live UI
github-reviewer run --dry-run          # force-override config dry_run
github-reviewer status                 # print SQLite summary tables
github-reviewer ensure-labels          # idempotently create canonical labels in every repo
```

### Cron (`crontab`)

```
0  * * * *   python -m github_reviewer run --mode=full
*/5 * * * *  python -m github_reviewer run --mode=fasttick
```

## File & Directory Map (Tree)

```
github-reviewer/
├── AGENTS.md                                    — this file
├── README.md                                    — public quick start, safety model, onboarding, troubleshooting
├── LICENSE                                      — MIT License
├── Dockerfile                                   — uv + python3.13, installs git, gh, gitleaks, supercronic, claude + codex (npm), tini
├── Makefile                                     — operational helpers (sync-auth, build, up, run-once, watch, test, lint…)
├── docker-compose.yaml                          — single `reviewer` service; binds ./config, ./projects, ./data, ./data/bot-home
├── pyproject.toml                               — package metadata, deps (httpx, aiosqlite, pydantic, click, rich, tenacity), ruff/mypy/pytest config
├── uv.lock                                      — uv lockfile
├── crontab                                      — supercronic schedule for full + fasttick ticks
├── .env.example                                 — GITHUB_TOKEN, GITHUB_BOT_LOGIN, REVIEWER_UID/GID, LOG_LEVEL
├── .dockerignore / .gitignore
│
├── bin/
│   └── sync-auth.sh                             — copy host Claude/Codex Pro creds into ./data/bot-home with 600 perms
│
├── config/
│   └── config.example.yaml                      — global runtime config (dry_run, concurrency, budgets, cron schedules)
│
├── projects/                                    — per-project overlays (READ-ONLY mount in container)
│   └── _example/
│       ├── project.yaml                         — repo, merge policy, risk bands eligible for auto-merge, analyzer model overrides
│       └── prompts/
│           ├── pr_review.md                     — PR-reviewer agent prompt (Template-substituted)
│           ├── issue_triage.md                  — issue-triage agent prompt
│           ├── risk_assessment.md               — risk-band rubric appended to the PR prompt
│           ├── contributor_comment.md           — author-facing tone guide (informational)
│           └── maintainer_comment.md            — maintainer-facing tone guide (informational)
│
├── src/
│   └── github_reviewer/
│       ├── __init__.py                          — package version
│       ├── __main__.py                          — `python -m github_reviewer` → cli.main
│       ├── cli.py                               — Click commands: run / ensure-labels / status
│       ├── orchestrator.py                      — top-level tick: project + item fan-out, run lifecycle, semaphores
│       ├── settings.py                          — env (pydantic-settings) + YAML GlobalConfig
│       ├── projects.py                          — load project.yaml + prompts/*.md → LoadedProject
│       ├── budget.py                            — per-tick + per-day token / API-call guard with circuit breaker
│       ├── labels.py                            — canonical `autoreview/*` labels + ensure_labels()
│       ├── logging_setup.py                     — Rich logging + EventBus log forwarder
│       │
│       ├── analyzers/
│       │   ├── base.py                          — Analyzer protocol, JSON schemas, extract_json, run_subprocess, scrubbed_env
│       │   ├── claude_runner.py                 — wraps `claude --print` (Pro OAuth via $HOME/.claude/.credentials.json)
│       │   ├── codex_runner.py                  — wraps `codex exec` (Pro OAuth via $HOME/.codex/auth.json)
│       │   ├── prompts.py                       — render_pr_prompt / render_issue_prompt + REQUIRED_*_JSON tail
│       │   └── merger.py                        — Codex-decides + Claude-second-opinion reconciliation, ≥2-band escalation
│       │
│       ├── decisions/                           — pure functions: input → typed Action; no side effects
│       │   ├── pr.py                            — PR pre-gate + post-analysis ladder → PRAction (labels/review/merge/dispatch)
│       │   └── issue.py                         — issue triage ladder → IssueAction
│       │
│       ├── workers/                             — execute decisions against GitHub
│       │   ├── context.py                       — WorkerContext dataclass (handles to settings, repo, gh, analyzers, bus)
│       │   ├── outbound.py                      — idempotent comment/review posting via hidden markers + outbox
│       │   ├── pr_worker.py                     — end-to-end PR processing (lock, clone, analyze, decide, act, persist)
│       │   └── issue_worker.py                  — end-to-end issue processing
│       │
│       ├── github/
│       │   ├── activity.py                      — activity normalization, hidden bot marker parsing, fingerprints, idempotency keys
│       │   ├── auth.py                          — GitHubAuth protocol; PATAuth for the bot PAT
│       │   ├── client.py                        — async httpx REST client with rate-limit backoff + budget call counter
│       │   └── models.py                        — Pydantic projections of GitHub API JSON (PR, Issue, CheckRun, WorkflowRun, reviews…)
│       │
│       ├── state/
│       │   ├── db.py                            — clean aiosqlite schema + WAL init
│       │   └── repository.py                    — DAO: locks, item state, outbox, runs, analyzer outputs, actions log, budget ledger
│       │
│       ├── workspace/
│       │   ├── cloner.py                        — managed reference repos + per-PR ephemeral `--shared` clones with LRU eviction (5 GiB)
│       │   └── secrets.py                       — gitleaks scan + redaction regex set (AWS, GitHub, OpenAI, Anthropic, PEM…)
│       │
│       └── ui/
│           ├── events.py                        — EventBus + run/item/analyzer/budget/log event dataclasses + RunState
│           ├── display.py                       — TTY Rich Live backend + non-TTY compact log backend
│           └── widgets.py                       — Rich tables/panels for the live UI
│
├── tests/
│   └── unit/
│       ├── test_activity_markers.py             — hidden markers, same-login human detection, idempotency keys
│       ├── test_cloner.py                       — managed reference path + git auth env behavior
│       ├── test_decisions_pr.py                 — gate ordering + edge cases
│       ├── test_extract_json.py                 — JSON extraction robustness
│       ├── test_fingerprints.py                 — input fingerprint stability around bot-owned labels
│       ├── test_merger.py                       — Codex/Claude reconciliation + divergence escalation
│       ├── test_outbound.py                     — outbox adoption of hidden-marker bot comments
│       ├── test_project_config.py               — GitHub HTTPS repo URL project config
│       └── test_repository_lock.py              — DB-level lock acquire / stale reclaim
│
└── data/                                        — runtime, NOT in image (bind-mounted)
    ├── reviewer.db                              — SQLite state (created on first run)
    ├── reference-repos/<repo>/                  — managed default-branch reference clones
    ├── worktrees/<repo>/<num>-<sha7>/           — ephemeral PR clones (LRU-evicted)
    └── bot-home/
        ├── .claude/.credentials.json            — Pro OAuth (mode 600, populated by `make sync-auth`)
        └── .codex/auth.json                     — Pro OAuth (mode 600, populated by `make sync-auth`)
```

## Coding Conventions

- **Python ≥ 3.13.** `from __future__ import annotations` is used throughout;
  prefer `X | None` over `Optional[X]`, `list[…]` over `List[…]`.
- **Async-first.** All I/O (GitHub, SQLite, subprocess) is async.
  Concurrency is bounded by `asyncio.Semaphore`, never unbounded `gather`.
- **Pydantic everywhere.** External JSON (GitHub, analyzer output, YAML) is
  validated through Pydantic; strict shapes inside the codebase use plain
  `dataclass`.
- **Pure decisions, dirty workers.** Files under `decisions/` must not call
  GitHub or touch the DB; they take a context object and return a typed
  Action. Workers execute the action.
- **Subprocess hygiene.** Use `analyzers.base.run_subprocess` and
  `scrubbed_env()` for any external CLI; `GITHUB_TOKEN` / `GH_TOKEN` /
  `GITHUB_AUTH_TOKEN` must never leak into agent processes.
- **Budget-aware.** Every GitHub call must go through `GitHubClient` so the
  `Budget` counter sees it. Long-running work checks `budget.is_tripped`
  before continuing.
- **Lint:** `ruff` (`E F I B UP ASYNC SIM RUF`, line-length 100, target
  `py313`). `make lint`.
- **Tests:** `pytest` with `asyncio_mode = "auto"`; unit tests live in
  `tests/unit/`. `make test`.

## AI Update Instructions

- Recursively scan the directory and keep this file in sync with reality.
- When **adding a new module** under `src/github_reviewer/`, append a row to
  the matching subsection in **Agents & Modules** and add the file to the
  tree in **File & Directory Map**.
- When **removing or renaming** a module, delete the corresponding entries
  from both sections — no changelog, no "removed" markers.
- When changing the **architecture flow** (e.g. swapping primary analyzer,
  adding a third agent, changing the gate ladder), update the diagram in
  **Architecture** and the relevant prose.
- When changing the **CLI / cron / Make surface**, update the
  **Operational Surface** tables.
- When the **prompt set** in `projects/_example/prompts/` grows or shrinks,
  update the prompt-agents table.
- Preserve the existing Markdown style (tables for catalogs, code-fenced
  trees, no emojis, no timestamps, no per-file changelog).
