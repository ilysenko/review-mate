# github-reviewer

Hourly-cron auto-reviewer for GitHub Pull Requests and Issues. Each tick:

1. Iterates configured projects.
2. Fetches open PRs and issues.
3. For PRs: gates on draft / fork / secrets / CI / mergeable_state / CODEOWNERS.
4. Runs **Claude Code** and **OpenAI Codex** agentic CLIs in parallel inside a per-PR ephemeral clone.
5. Codex's verdict drives the action; Claude is a second opinion. If they diverge by 2+ risk bands, the item is auto-escalated to `needs-human`.
6. Auto-merges trivial/low-risk PRs (when allowed). Otherwise labels and posts an English review.
7. For issues: triages, asks reporter for missing info, or labels `needs-human` with a maintainer summary.

State is in SQLite at `data/reviewer.db`. Labels mirror state on the issue/PR for human visibility. Bot comments/reviews include hidden `github-reviewer:v1` markers and are published through an idempotent outbox so repeated runs do not post duplicates.

## Authentication: Claude Pro + Codex Pro (no API keys)

The bot does **not** use any LLM API key. It relies on your existing Claude Code Pro and Codex Pro subscriptions, authenticated via browser-based OAuth. The OAuth credential files are copied from your host into an isolated bot HOME at `./data/bot-home/` so that bot-driven sessions never pollute your personal CLI history.

Setup (one-time + after every host re-login):

```bash
# On the host: log in interactively, browser opens
claude /login
codex login

# Copy credential files into the bot HOME
make sync-auth
```

`make sync-auth` reads `~/.claude/.credentials.json` and `~/.codex/auth.json`, copies them into `./data/bot-home/.{claude,codex}/` with mode 600, and chowns to the configured `REVIEWER_UID`/`REVIEWER_GID`. If either OAuth token expires (months), repeat the steps above.

## Quick start

```bash
cp .env.example .env                       # set GITHUB_TOKEN + GITHUB_BOT_LOGIN
cp config/config.example.yaml config/config.yaml
cp -r projects/_example projects/my-repo
$EDITOR projects/my-repo/project.yaml
$EDITOR projects/my-repo/prompts/*.md

make sync-auth        # populate ./data/bot-home with OAuth tokens (one-time)
make build            # docker compose build
make auth-doctor      # confirms claude + codex run inside the container
make up               # build + docker compose up -d (supercronic schedules: hourly + 5-min)
make logs             # tail
```

Interactive single-tick run with the full Rich live UI:

```bash
make run-once
# = docker compose run --rm -it --build reviewer github-reviewer run --mode=once
```

## Commands

- `github-reviewer run --mode=full` — full hourly tick (analyzers run).
- `github-reviewer run --mode=fasttick` — only PRs in `awaiting_tests`/`tests_failed` (cheap, no analyzers unless CI completed).
- `github-reviewer run --mode=once` — one-shot interactive run with Rich live UI.
- `github-reviewer status` — print a summary table of items in SQLite.
- `github-reviewer ensure-labels` — create canonical labels in every configured repo.

## Safety

- `dry_run: true` in `config/config.yaml` is the default. Bot comments "would have merged" but never actually merges.
- PRs from forks never auto-merge unless `allow_fork_automerge: true` per project.
- PRs touching CODEOWNERS paths never auto-merge.
- Diffs are pre-scanned with gitleaks; if hits, raw diff is never sent to analyzers.
- Bot can never push: subprocesses are spawned with `GITHUB_TOKEN` scrubbed from env.
- GitHub API call budget cap with circuit breaker; analyzer rate-limit failures also trip the breaker.

See `/home/igor/.claude/plans/compressed-strolling-lobster.md` for the full design.
