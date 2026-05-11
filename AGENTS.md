# AGENTS Documentation

## Overview

`github-reviewer` (public name: **GitHub Review Mate**) is an **hourly-cron
auto-reviewer for GitHub Pull Requests and Issues**. It is a containerised
Python service that, on every tick, fans out across configured repositories,
fetches open PRs/issues, runs **two
agentic CLIs in parallel** — **Claude Code** (`claude --print`) and **OpenAI
Codex** (`codex exec`) — inside a repo checkout, then merges their structured
verdicts and acts on the GitHub side (label, comment, review, optionally
auto-merge). PR analysis uses an ephemeral PR-head checkout; issue triage runs
inside the managed reference repo.

Key design points:

- **No LLM API keys.** Both CLIs authenticate via existing **Claude Pro /
  Codex Pro** OAuth tokens, copied from the host into an isolated bot `HOME`
  at `./data/bot-home/` by `make sync-auth`. This keeps the bot's CLI history
  out of the developer's personal one. The low-cost comment classifier also
  uses these CLIs, not OpenAI/Anthropic API keys.
- **Codex's verdict drives the action; Claude is a second opinion.** If the
  two analyzers disagree by **≥ 2 risk bands**, the item is auto-escalated to
  `autoreview/needs-human`.
- **State lives in SQLite** (`data/reviewer.db`); GitHub labels mirror state
  on the issue/PR for human visibility. Normal runs sync canonical labels at
  project startup, so `ensure-labels` is a manual repair command rather than a
  required setup step.
- **Repositories are always cloned by the bot.** Project configs use a full
  GitHub HTTPS clone URL such as `repo: https://github.com/owner/repo.git`;
  managed reference checkouts live in `data/reference-repos/`.
- **Safety first:** gitleaks scans PR checkouts before the diff is sent to
  analyzers; raw diffs with secret hits are never sent to Codex or Claude.
  Analyzer subprocesses run with GitHub and LLM API key env vars scrubbed, so
  the agents physically cannot push, call the GitHub API as the bot, or use
  accidental host API keys. Claude is launched with only `Read,Grep,Glob`,
  strict MCP config, no plugin skills, no Chrome, no session persistence, and
  user-only settings. Codex is launched as ephemeral/read-only with user
  config, rules, project docs, MCP apps, apps, browser, plugins, multi-agent,
  image, search, and hooks disabled. Git clone and fetch use the PAT through a
  non-interactive git extraheader. PRs from forks and PRs touching `CODEOWNERS`
  paths never auto-merge. `dry_run: true` is the default.
- **Comment spam gate:** new/edited human comments are first classified by a
  cheap Codex CLI pass (`gpt-5.4-mini`, low effort by default) with Claude
  CLI fallback. Low-signal comments update the activity cursor but do not
  change the actionable fingerprint or trigger a full review.
- **Budget circuit breaker** caps per-tick API calls and per-tick / per-day
  tokens; exceeding any cap halts the rest of the run gracefully.

## Architecture

### Top-level flow

```
supercronic / make run-once / make watch
            │
            ▼
python -m github_reviewer run --mode={full|fasttick|once|watch}
            │
            ▼
cli.py::run ──> orchestrator._setup
            │        ├─ load GlobalConfig
            │        ├─ init_db + Repository
            │        ├─ EventBus + Rich display
            │        ├─ load_all_projects(projects/*.yaml)
            │        └─ per-project Semaphore
            ▼
orchestrator._run_one_tick
            │
            ├─ reclaim orphan DB locks from prior killed runs
            ├─ create per-tick Budget from SQLite daily ledger
            ├─ start run row
            └─ open GitHubClient
                  │
                  ▼
          per-project fan-out
                  │
                  ├─ full/once/watch: list open PRs + issues
                  ├─ fasttick: re-poll PRs in awaiting_tests/tests_failed
                  ├─ labels.sync_labels
                  ├─ workspace/cloner.ensure_reference_repo
                  ├─ build enabled analyzers from project.yaml
                  └─ per-item fan-out
```

### PR item flow

```
workers/pr_worker.process_pr
    │
    ├─ snapshot prior item state, then acquire DB lock
    ├─ fetch full PR, comments, reviews, review comments, checks, workflow runs
    ├─ normalize activity and parse hidden github-reviewer:v1 markers
    ├─ classify new/edited human activity with the comment classifier
    ├─ compute actionable fingerprint from head SHA, actionable activity, checks, labels
    ├─ same actionable fingerprint? no-op, or 48h needs-info grace escalation
    ├─ quick gates: manual skip / draft
    ├─ workspace/cloner.clone_pr from managed reference repo
    ├─ gitleaks scan cloned tree
    ├─ fetch changed files + CODEOWNERS
    ├─ pre-analysis gate: secrets, CI state, workflow approval/dispatch, conflicts
    ├─ render PR prompt with diff excerpt + project prompt templates
    ├─ run Codex + Claude in parallel inside the PR checkout
    ├─ parse analyzer JSON and merge reports
    ├─ decisions/pr.decide_after_analysis -> PRAction
    ├─ workers/outbound hidden-marker + SQLite outbox dedupe + outbound safety guard
    ├─ execute GitHub actions: labels, review/comment, workflow approve/dispatch, merge
    └─ persist item state, analyzer outputs, outbox, actions log
```

### Issue item flow

```
workers/issue_worker.process_issue
    │
    ├─ snapshot prior item state, then acquire DB lock
    ├─ fetch comments
    ├─ normalize activity and parse hidden github-reviewer:v1 markers
    ├─ classify new/edited human activity with the comment classifier
    ├─ compute actionable fingerprint from title, body, actionable activity, labels
    ├─ same actionable fingerprint? no-op, or 48h needs-info grace escalation
    ├─ pre-analysis gate: manual skip
    ├─ render issue prompt with project prompt template
    ├─ run Codex + Claude in parallel inside the managed reference repo
    ├─ parse analyzer JSON and merge reports
    ├─ decisions/issue.decide_after_analysis -> IssueAction
    ├─ workers/outbound hidden-marker + SQLite outbox dedupe + outbound safety guard
    ├─ execute GitHub actions: labels and issue comment
    └─ persist item state, analyzer outputs, outbox, actions log
```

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
- **`once`** — one-shot interactive run with a Rich live UI; same item
  selection as `full`.
- **`watch`** — foreground loop with the Rich live UI; each tick uses the
  `full` item selection and shows a header countdown while sleeping for
  `--watch-interval` seconds.

### Configuration layers

| Layer            | Source                                  | What lives there                                                |
|------------------|-----------------------------------------|-----------------------------------------------------------------|
| Process env      | `.env` + container env                  | `GITHUB_TOKEN`, `GITHUB_BOT_LOGIN`, `LOG_LEVEL`, `TZ`, `GH_REVIEWER_*` paths |
| Global runtime   | `config/config.yaml`                    | `dry_run`, concurrency, budgets                              |
| Per-project      | `projects/<name>/project.yaml`          | GitHub HTTPS repo URL, merge policy, risk bands, analyzer models, comment-classifier and outbound-guard models |
| Per-project text | `projects/<name>/prompts/*.md`          | prompt templates for the two agentic CLIs                       |

Settings are loaded by `pydantic-settings` (`settings.py`) for env vars and
plain `pyyaml` + `pydantic` for YAML.
Project directories whose names start with `.` or `_` are ignored; `_example`
is the canonical template and is never processed as a live project.

## Agents & Modules

### The two AI agents

These are **external CLI binaries** invoked as subprocesses from the
container; the Python code here is the orchestrator.

| Agent      | Binary    | Wrapper file                       | Auth source (inside container)                  |
|------------|-----------|------------------------------------|-------------------------------------------------|
| Claude     | `claude --print --output-format text --tools Read,Grep,Glob --setting-sources user --strict-mcp-config --disable-slash-commands --no-chrome --no-session-persistence --max-turns 30` | `analyzers/claude_runner.py` | `$HOME/.claude/.credentials.json` (Claude Pro) |
| Codex      | `codex exec --skip-git-repo-check --cd <workdir> --ephemeral --ignore-user-config --ignore-rules --disable apps --disable enable_mcp_apps --disable browser_use --disable browser_use_external --disable plugins --disable multi_agent --disable computer_use --disable image_generation --disable tool_search --disable hooks -c project_doc_max_bytes=0 --sandbox read-only` | `analyzers/codex_runner.py` | `$HOME/.codex/auth.json` (Codex Pro) |

The comment classifier is not a third API integration. It is a short prompt
sent through the same hardened wrappers. Codex uses the same read-only,
MCP/plugin-disabled command, and Claude fallback uses the same isolation with
`--max-turns 3`.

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
| `cli.py`             | Click CLI: `run` (with `--mode`, `--watch-interval`, `--dry-run`), `auth-doctor`, `security-doctor`, `ensure-labels`, `status`. Bootstraps logging + bus + asyncio loop. |
| `doctor.py`          | Read-only auth/config/repository preflight for `auth-doctor`, plus local analyzer-hardening and bot-home MCP/plugin checks for `security-doctor`. |
| `orchestrator.py`    | Top-level run loop: setup, watch loop, budget, orphan-lock reclaim, project/item semaphores, managed reference clone, run lifecycle events. |
| `settings.py`        | `pydantic_settings` envs (`GITHUB_TOKEN`, `GH_REVIEWER_*` paths, log level) + `GlobalConfig`; exposes DB, worktree, and reference-repo paths. |
| `projects.py`        | Loads each `projects/<name>/project.yaml` → `ProjectConfig`, plus the five prompt Markdowns into a frozen `Prompts`.  |
| `budget.py`          | Thread-safe per-tick + per-day budget tracker with circuit breaker; tripped state halts further work.                 |
| `labels.py`          | Canonical bot label set (PR + issue), prefix scoping, stale-state cleanup helpers, cheap `sync_labels()`, and idempotent `ensure_labels()`. |
| `logging_setup.py`   | Rich-handler stdlib logging + `BusHandler` so log lines appear in the live UI.                                        |

#### `src/github_reviewer/analyzers/`

| File              | Responsibility                                                                                                       |
|-------------------|----------------------------------------------------------------------------------------------------------------------|
| `base.py`         | `Analyzer` protocol, `AnalyzerRawResult`, `PRAnalyzerResult` / `IssueAnalyzerResult` schemas, `extract_json`, `run_subprocess` helper, `scrubbed_env` (drops GitHub and LLM API-key env vars). |
| `comment_classifier.py` | CLI-based classifier for new/edited human comments; emits `ignore/substantive/answered_question/requested_review/reported_fix/question_to_bot/needs_human`. |
| `claude_runner.py`| Runs hardened `claude --print`: read-only built-in tools, user-only settings, strict MCP config, no plugin skills, no Chrome, no session persistence; prompt fed via stdin. |
| `codex_runner.py` | Runs hardened `codex exec`: ephemeral, ignores user config/rules/project docs, disables MCP/apps/plugins/browser/multi-agent/search/image/hooks, read-only sandbox. |
| `prompts.py`      | `render_pr_prompt` / `render_issue_prompt` — `Template.safe_substitute` + appends `REQUIRED_PR_JSON` / `REQUIRED_ISSUE_JSON` schema reminder. |
| `merger.py`       | Reconciles two reports: Codex wins; ≥ 2 risk-band gap flips `divergence_escalated → needs-human`.                    |

#### `src/github_reviewer/decisions/`

Pure functions: input → typed `*Action` dataclass. The worker executes; the
decision module never calls GitHub.

| File         | Responsibility                                                                                                |
|--------------|---------------------------------------------------------------------------------------------------------------|
| `_grace.py`  | Shared 48-hour needs-info grace-period helper for PR author / issue reporter waits.                           |
| `pr.py`      | PR decision ladder: `pre_analysis_gate` (draft/fork/secrets/CI/conflict/CODEOWNERS), `decide_after_analysis` → `PRAction` (labels/review/merge/comment/workflow-dispatch/approve). |
| `issue.py`   | Issue triage decision ladder → `IssueAction`.                                                                 |

#### `src/github_reviewer/workers/`

| File              | Responsibility                                                                                                     |
|-------------------|--------------------------------------------------------------------------------------------------------------------|
| `comment_gate.py` | Shared anti-spam gate: finds new/edited human activity, runs the CLI classifier, and returns actionable activity parts. |
| `context.py`      | `WorkerContext` dataclass: handles to settings, repo (DB), gh client, cloner, project, analyzers, bus, run_id.     |
| `outbound.py`     | Idempotent GitHub comment/review posting through hidden `github-reviewer:v1` markers and SQLite `outbox_actions`.  |
| `outbound_guard.py` | Last-line safety guard for outbound GitHub text: deterministic secret redaction plus cheap Claude allow/redact/block classifier. |
| `pr_worker.py`    | End-to-end PR processing: lock → fetch activity/checks → comment gate → actionable fingerprint → clone → secrets/CODEOWNERS/CI gates → render prompt → run analyzers → merge → decide → execute → persist → emit events. |
| `issue_worker.py` | End-to-end issue processing: lock → fetch activity → comment gate → actionable fingerprint → render prompt → run analyzers in the reference repo → merge → decide → execute → persist. |

#### `src/github_reviewer/github/`

| File         | Responsibility                                                                                            |
|--------------|-----------------------------------------------------------------------------------------------------------|
| `activity.py`| Normalizes issue/PR activity, parses hidden bot markers, tracks activity cursors/actionable parts, and computes idempotency keys. |
| `auth.py`    | `GitHubAuth` protocol; `PATAuth` for the bot PAT today. Designed so a GitHub App auth can drop in later.  |
| `client.py`  | Async REST client over `httpx` with rate-limit-aware retry/backoff; counts every call into the budget.   |
| `models.py`  | Loose Pydantic models (`extra=ignore`) for PRs, issues, comments, reviews, checks, workflow runs, etc. |

#### `src/github_reviewer/state/`

| File              | Responsibility                                                                                                |
|-------------------|---------------------------------------------------------------------------------------------------------------|
| `db.py`           | `aiosqlite` connection helpers, schema v2 (`items`, `item_events`, `outbox_actions`, runs, analyzer outputs, actions log, budget ledger), WAL pragma, reset-on-version-mismatch. |
| `repository.py`   | DAO over the schema: lock acquire/release, item state transitions, outbox writes, run lifecycle, budget ledger writes. |

#### `src/github_reviewer/workspace/`

| File          | Responsibility                                                                                                       |
|---------------|----------------------------------------------------------------------------------------------------------------------|
| `cloner.py`   | `Cloner` creates/updates managed reference repos in `data/reference-repos/`, uses non-interactive git with PAT Basic auth + timeout, makes per-PR ephemeral clones at `data/worktrees/<repo>/<num>-<sha7>/`, fetches PR heads, checks out detached, LRU-evicts old clones (5 GiB cap). |
| `secrets.py`  | Pre-prompt `gitleaks` scan + regex-based redaction patterns for AWS keys, GitHub PATs, OpenAI / Anthropic keys, bearer tokens, PEM private keys. |

#### `src/github_reviewer/ui/`

| File         | Responsibility                                                                                            |
|--------------|-----------------------------------------------------------------------------------------------------------|
| `events.py`  | Event dataclasses (`RunStarted`, `ItemStarted`, `CommentGateFinished`, `AnalyzerFinished`, `WatchSleepStarted`, `BudgetUpdated`, `LogLine`, …), `EventBus`, `RunState` aggregate. |
| `display.py` | Two backends: full Rich `Live` UI for TTY (`once` / `watch`); compact log streamer for cron / non-TTY.    |
| `widgets.py` | Rich panels for the live UI (activity feed, compact project blocks, header clocks, log tail).             |

### Tests (`tests/unit/`)

| File                         | Coverage                                                                  |
|------------------------------|---------------------------------------------------------------------------|
| `test_activity_markers.py`   | Hidden marker behavior, same-login human detection, idempotency keys. |
| `test_analyzer_hardening.py` | Claude/Codex command builders and classifier analyzer isolation flags. |
| `test_cloner.py`             | Managed reference path + non-interactive git auth env behavior.           |
| `test_comment_classifier.py` | Comment-classifier JSON parsing and validation.                           |
| `test_decisions_pr.py`       | PR decision ladder gates and post-analysis branching.                     |
| `test_doctor.py`             | Doctor report status aggregation plus security-doctor bot-home checks.    |
| `test_extract_json.py`       | JSON extraction from messy CLI output (fenced + brace-balanced fallback). |
| `test_fingerprints.py`       | Actionable input fingerprint stability around labels, comments, PR heads. |
| `test_labels.py`             | Canonical label prefixing, stale-state cleanup, and cheap sync behavior.  |
| `test_merger.py`             | Codex/Claude reconciliation + divergence escalation.                      |
| `test_outbound.py`           | Outbox adoption of hidden-marker bot comments.                            |
| `test_outbound_guard.py`     | Outbound guard redaction/blocking and model fail-closed behavior.         |
| `test_project_config.py`     | GitHub HTTPS repo URL project config.                                     |
| `test_repository_lock.py`    | DB-level item lock acquire / stale reclaim + outbox retry.                |
| `test_ui_state.py`           | Live UI state aggregation, comment-gate visibility, compact project rendering. |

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
| `make auth-doctor`| Build/run the container auth doctor; checks CLI auth and read-only GitHub access.       |
| `make security-doctor` | Build/run the analyzer-hardening and bot-home MCP/plugin isolation doctor.        |
| `make test`       | `uv run pytest tests/unit -q`.                                                          |
| `make lint`       | `uv run ruff check src tests`.                                                          |

### CLI subcommands

```
github-reviewer run --mode=full        # full hourly tick
github-reviewer run --mode=fasttick    # cheap re-poll of awaiting_tests items
github-reviewer run --mode=once        # one-shot, Rich live UI
github-reviewer run --mode=watch       # foreground loop with Rich live UI
github-reviewer run --dry-run          # force-override config dry_run
github-reviewer auth-doctor            # read-only auth/config/repo/API preflight
github-reviewer security-doctor        # analyzer hardening + bot-home MCP/plugin preflight
github-reviewer status                 # print SQLite summary tables
github-reviewer ensure-labels          # optional manual canonical-label repair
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
├── assets/
│   └── img.png                                  — README screenshot of the Rich live UI
├── Dockerfile                                   — uv + python3.13, installs git, gh, gitleaks, supercronic, claude + codex (npm), tini
├── Makefile                                     — operational helpers (sync-auth, auth/security doctors, build, up, run-once, watch, test, lint…)
├── docker-compose.yaml                          — single `reviewer` service; binds ./config, ./projects, ./data, ./data/bot-home
├── pyproject.toml                               — package metadata, deps (httpx, aiosqlite, pydantic, click, rich, tenacity), ruff/mypy/pytest config
├── uv.lock                                      — uv lockfile
├── crontab                                      — supercronic schedule for full + fasttick ticks
├── .env.example                                 — GITHUB_TOKEN, GITHUB_BOT_LOGIN, REVIEWER_UID/GID, LOG_LEVEL, TZ
├── .dockerignore / .gitignore
│
├── bin/
│   └── sync-auth.sh                             — copy host Claude/Codex Pro creds into ./data/bot-home with 600 perms
│
├── config/
│   └── config.example.yaml                      — global runtime config (dry_run, concurrency, budgets)
│
├── projects/                                    — per-project overlays (read-only mount; names starting . or _ are ignored)
│   ├── _example/
│   │   ├── project.yaml                         — repo, merge policy, risk bands, analyzer/comment/outbound guard model overrides
│   │   └── prompts/
│   │       ├── pr_review.md                     — PR-reviewer agent prompt (Template-substituted)
│   │       ├── issue_triage.md                  — issue-triage agent prompt
│   │       ├── risk_assessment.md               — risk-band rubric appended to the PR prompt
│   │       ├── contributor_comment.md           — author-facing tone guide (informational)
│   │       └── maintainer_comment.md            — maintainer-facing tone guide (informational)
│   ├── codex-app/                               — disabled local project config for ilysenko/codex-desktop-linux
│   │   ├── project.yaml
│   │   └── prompts/*.md
│   └── test-repo/                               — enabled local project config for ilysenko/test-repo
│       ├── project.yaml
│       └── prompts/*.md
│
├── src/
│   └── github_reviewer/
│       ├── __init__.py                          — package version
│       ├── __main__.py                          — `python -m github_reviewer` → cli.main
│       ├── cli.py                               — Click commands: run / auth-doctor / security-doctor / ensure-labels / status
│       ├── doctor.py                            — auth/config/repository/API preflight + analyzer-hardening checks
│       ├── orchestrator.py                      — setup, watch loop, project + item fan-out, reference clones, run lifecycle
│       ├── settings.py                          — env (pydantic-settings) + YAML GlobalConfig + runtime paths
│       ├── projects.py                          — load project.yaml + prompts/*.md → LoadedProject
│       ├── budget.py                            — per-tick + per-day token / API-call guard with circuit breaker
│       ├── labels.py                            — canonical labels + prefix scoping + stale-state cleanup + sync_labels()/ensure_labels()
│       ├── logging_setup.py                     — Rich logging + EventBus log forwarder
│       │
│       ├── analyzers/
│       │   ├── __init__.py
│       │   ├── base.py                          — Analyzer protocol, JSON schemas, extract_json, run_subprocess, scrubbed_env
│       │   ├── comment_classifier.py            — cheap CLI classifier for new/edited human comments
│       │   ├── claude_runner.py                 — hardened `claude --print` wrapper (Pro OAuth via $HOME/.claude/.credentials.json)
│       │   ├── codex_runner.py                  — hardened `codex exec` wrapper (Pro OAuth via $HOME/.codex/auth.json)
│       │   ├── prompts.py                       — render_pr_prompt / render_issue_prompt + REQUIRED_*_JSON tail
│       │   └── merger.py                        — Codex-decides + Claude-second-opinion reconciliation, ≥2-band escalation
│       │
│       ├── decisions/                           — pure functions: input → typed Action; no side effects
│       │   ├── __init__.py
│       │   ├── _grace.py                        — shared 48h needs-info grace-period helper
│       │   ├── pr.py                            — PR pre-gate + post-analysis ladder → PRAction (labels/review/merge/dispatch)
│       │   └── issue.py                         — issue triage ladder → IssueAction
│       │
│       ├── workers/                             — execute decisions against GitHub
│       │   ├── __init__.py
│       │   ├── comment_gate.py                  — shared actionable-comment anti-spam gate
│       │   ├── context.py                       — WorkerContext dataclass (handles to settings, repo, gh, analyzers, bus)
│       │   ├── outbound.py                      — idempotent comment/review posting via hidden markers + outbox
│       │   ├── outbound_guard.py                — outbound comment/review safety guard
│       │   ├── pr_worker.py                     — end-to-end PR processing (lock, clone, analyze, decide, act, persist)
│       │   └── issue_worker.py                  — end-to-end issue processing
│       │
│       ├── github/
│       │   ├── __init__.py
│       │   ├── activity.py                      — activity normalization, hidden bot marker parsing, fingerprints, idempotency keys
│       │   ├── auth.py                          — GitHubAuth protocol; PATAuth for the bot PAT
│       │   ├── client.py                        — async httpx REST client with rate-limit backoff + budget call counter
│       │   └── models.py                        — Pydantic projections of GitHub API JSON (PR, Issue, CheckRun, WorkflowRun, reviews…)
│       │
│       ├── state/
│       │   ├── __init__.py
│       │   ├── db.py                            — schema v2 + WAL init + reset on schema-version mismatch
│       │   └── repository.py                    — DAO: locks, item state, outbox, runs, analyzer outputs, actions log, budget ledger
│       │
│       ├── workspace/
│       │   ├── __init__.py
│       │   ├── cloner.py                        — managed reference repos + non-interactive git auth/timeouts + per-PR `--shared` clones
│       │   └── secrets.py                       — gitleaks scan + redaction regex set (AWS, GitHub, OpenAI, Anthropic, PEM…)
│       │
│       └── ui/
│           ├── __init__.py
│           ├── events.py                        — EventBus + run/item/analyzer/budget/log event dataclasses + RunState
│           ├── display.py                       — TTY Rich Live backend + non-TTY compact log backend
│           └── widgets.py                       — Rich tables/panels for the live UI
│
├── tests/
│   ├── __init__.py
│   └── unit/
│       ├── __init__.py
│       ├── test_activity_markers.py             — hidden markers, same-login human detection, idempotency keys
│       ├── test_analyzer_hardening.py           — Claude/Codex analyzer isolation command flags
│       ├── test_cloner.py                       — managed reference path + non-interactive git auth env behavior
│       ├── test_comment_classifier.py           — classifier JSON parsing and validation
│       ├── test_decisions_pr.py                 — gate ordering + edge cases
│       ├── test_doctor.py                       — auth/security doctor report aggregation and bot-home checks
│       ├── test_extract_json.py                 — JSON extraction robustness
│       ├── test_fingerprints.py                 — actionable input fingerprint stability around labels/comments/PR heads
│       ├── test_labels.py                       — canonical label prefixing, stale-state cleanup, and cheap sync behavior
│       ├── test_merger.py                       — Codex/Claude reconciliation + divergence escalation
│       ├── test_outbound.py                     — outbox adoption of hidden-marker bot comments
│       ├── test_outbound_guard.py               — outbound safety guard redaction/blocking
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
  `GITHUB_AUTH_TOKEN` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` must never leak
  into agent processes.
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
