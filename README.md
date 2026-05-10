# GitHub Review Mate

![GitHub Review Mate live UI](assets/screenshot.png)

GitHub Review Mate is a containerized GitHub bot that reviews open pull requests
and triages open issues on a schedule. The CLI command is still
`github-reviewer`. It runs two local agentic CLIs in
parallel, OpenAI Codex CLI and Claude Code, compares their structured outputs,
and then leaves useful GitHub-side state: labels, PR reviews, issue replies, and
optional auto-merge actions.

It is built for maintainers who want a steady first-pass reviewer that can:

- summarize what changed in a PR and recommend the next action;
- label risk (`trivial`, `low`, `medium`, `high`, `needs-info`);
- ask authors or reporters for missing information;
- answer straightforward usage questions from the repository context;
- avoid duplicate comments across repeated runs;
- keep humans in charge for risky, unclear, forked, or CODEOWNERS-covered PRs.

The default mode is safe: `dry_run: true`, no auto-merge, GitHub token removed
from analyzer subprocesses, secret scanning before PR analysis, and an SQLite
outbox that prevents repeated comments.

## How It Works

Each tick:

1. Loads projects from `projects/<name>/project.yaml`.
2. Fetches open PRs and issues through the GitHub API.
3. Syncs the bot's GitHub labels if the token has write access.
4. Prepares a managed reference clone under `data/reference-repos/`.
5. Normalizes existing GitHub activity and detects previous bot comments by
   hidden markers.
6. For PRs, creates an ephemeral checkout of the PR head.
7. Runs Codex CLI and Claude Code in parallel.
8. Merges their reports. Codex drives the final recommendation; Claude is a
   second opinion.
9. Applies labels, posts a PR review or issue comment, and optionally merges.

Bot-authored comments include a hidden `github-reviewer:v1` marker. That marker
is the only source of truth for recognizing bot output, which keeps same-account
human comments from being ignored accidentally.

Runtime state lives in `data/reviewer.db`. Managed repository clones live in
`data/reference-repos/`, and temporary PR checkouts live in `data/worktrees/`.

## Architecture

```mermaid
flowchart TD
    A["supercronic / make run-once / make watch"] --> B["github-reviewer run"]
    B --> C["Load config, projects, SQLite, EventBus"]
    C --> D["Start per-tick budget"]
    D --> E{"For each enabled project"}
    E --> F["List open PRs and issues"]
    F --> G["Sync bot labels"]
    G --> H["Prepare managed reference clone"]
    H --> I{"Process items with a semaphore"}

    I --> I1["PR worker"]
    I1 --> I2["Fetch PR details, activity, checks"]
    I2 --> I3["Compute input fingerprint"]
    I3 --> I4{"Unchanged input?"}
    I4 -->|yes| I5["No-op or grace-period escalation"]
    I4 -->|no| I6["Quick gates: skip / draft"]
    I6 --> I7["Ephemeral PR checkout"]
    I7 --> I8["gitleaks scan, files, CODEOWNERS, CI gates"]
    I8 --> I9["Run Codex and Claude in parallel"]
    I9 --> I10["Merge reports and decide action"]

    I --> J1["Issue worker"]
    J1 --> J2["Fetch comments and activity"]
    J2 --> J3["Compute input fingerprint"]
    J3 --> J4{"Unchanged input?"}
    J4 -->|yes| J5["No-op or grace-period escalation"]
    J4 -->|no| J6["Run Codex and Claude in reference repo"]
    J6 --> J7["Merge reports and decide action"]

    I10 --> K["Outbox and hidden marker dedupe"]
    J7 --> K
    I5 --> K
    J5 --> K
    K --> L["GitHub labels, comments, reviews, merge"]
    L --> M["Persist state in SQLite"]
```

## Requirements

- Docker and Docker Compose.
- A GitHub personal access token for the bot account.
- Claude Code installed and logged in on the host.
- OpenAI Codex CLI installed and logged in on the host.

The bot does not need LLM API keys. It uses your existing Claude Code and Codex
CLI OAuth sessions, copied into an isolated bot home under `./data/bot-home/`.

## GitHub Token

Create a token from GitHub's
[personal access token settings](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens).
Use a **fine-grained personal access token** when possible:

- Resource owner: the user or organization that owns the repositories.
- Repository access: **Only selected repositories**, then select every repo in
  `projects/*/project.yaml`.
- Repository permissions:

| Permission      | Access | Why Review Mate needs it |
|-----------------|--------|---------------------------|
| Metadata        | Read   | Required by GitHub for repository API access. |
| Contents        | Read   | Clone over HTTPS and read `CODEOWNERS`; use **Write** only if `auto_merge: true`. |
| Pull requests   | Write  | List/read PRs and create PR reviews. |
| Issues          | Write  | Read issues, add issue/PR comments, and manage labels. |
| Checks          | Read   | Read check runs before reviewing or merging. |
| Actions         | Read   | Read workflow runs; use **Write** only if `triggers_workflow_dispatch` is enabled or you want the bot to approve first-time-contributor fork workflows. |

The token cannot grant permissions the token owner does not already have. If
your organization blocks fine-grained tokens, or if the Checks API fails for
your setup, use a classic PAT with the `repo` scope as the fallback.

GitHub's permission references are here:
[fine-grained PAT permissions](https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens),
[labels](https://docs.github.com/rest/issues/labels),
[PR reviews](https://docs.github.com/en/rest/pulls/reviews),
[PR merge](https://docs.github.com/en/rest/pulls/pulls),
[workflow dispatch](https://docs.github.com/en/rest/actions/workflows), and
[check runs](https://docs.github.com/en/rest/checks/runs).

## Quick Start

1. Create local config files:

```bash
cp .env.example .env
cp config/config.example.yaml config/config.yaml
cp -r projects/_example projects/my-repo
```

2. Generate a GitHub token with the permissions above, then edit `.env`:

```dotenv
GITHUB_TOKEN=ghp_your_bot_token
GITHUB_BOT_LOGIN=your-bot-login
```

3. Edit `projects/my-repo/project.yaml`:

```yaml
repo: https://github.com/your-org/your-repo.git
default_branch: main
auto_merge: false
enabled: true
```

You usually do not need to edit `docker-compose.yaml`. Repositories are cloned
automatically into `./data/reference-repos/`.

4. Log in to both CLIs on the host, then copy their OAuth files into the bot
home:

```bash
claude /login
codex login
make sync-auth
```

5. Run the read-only doctor. It checks Docker CLI auth, config, clone access,
   and GitHub read permissions for every enabled project:

```bash
make auth-doctor
```

6. Run one interactive tick:

```bash
make run-once
```

7. Run continuously in the foreground:

```bash
make watch WATCH_INTERVAL=300
```

8. Run as the scheduled service:

```bash
make up
make logs
```

## Adding Repositories

Create one directory per repository:

```bash
cp -r projects/_example projects/api
$EDITOR projects/api/project.yaml
$EDITOR projects/api/prompts/*.md
```

Minimal config:

```yaml
repo: https://github.com/your-org/api.git
default_branch: main
auto_merge: false
enabled: true
```

The `repo` value must be a GitHub HTTPS clone URL. The reviewer always manages
its own local clone under `data/reference-repos/`. Directories whose names start
with `_` or `.` are ignored, so `projects/_example` is only a template.

## Common Commands

```bash
make sync-auth      # copy Claude/Codex OAuth files into ./data/bot-home
make auth-doctor    # read-only check of CLIs, config, clone access, GitHub reads
make run-once       # one interactive tick with the Rich live UI
make watch          # foreground watch loop, Ctrl+C to stop
make up             # build and start the scheduled service
make logs           # follow container logs
make down           # stop the service
make test           # run unit tests
make lint           # run ruff
```

Direct CLI commands inside the container:

```bash
github-reviewer run --mode=full
github-reviewer run --mode=fasttick
github-reviewer run --mode=once
github-reviewer run --mode=watch --watch-interval=300
github-reviewer auth-doctor
github-reviewer ensure-labels    # optional manual label repair
github-reviewer status
```

## Safety Model

- `dry_run: true` is the default in `config/config.yaml`.
- Fork PRs never auto-merge unless explicitly enabled per project.
- PRs touching CODEOWNERS-covered paths never auto-merge.
- Diffs are scanned with gitleaks before being sent to analyzers.
- `GITHUB_TOKEN`, `GH_TOKEN`, and `GITHUB_AUTH_TOKEN` are removed from analyzer
  subprocess environments.
- Every outbound comment/review goes through an SQLite outbox keyed by item,
  action, and input fingerprint.
- Existing bot comments are recognized only by the hidden `github-reviewer:v1`
  marker.
- `ensure-labels` is optional; normal runs sync canonical labels before
  processing a project.

## Auth Doctor Notes

`make auth-doctor` is intentionally read-only. It verifies the paths the bot
uses for reading repositories, PRs, issues, checks, workflow runs, comments, and
clone access. It does not post test comments, create PR reviews, dispatch
workflows, approve workflow runs, or merge a PR, so it reports those write
permissions as not live-tested.

## Troubleshooting

### I changed code, but Docker still runs the old behavior

Use the Make targets. `make up`, `make run-once`, and `make watch` all include
`--build`, so the image is rebuilt after source changes.

### Claude or Codex fails in Docker

Run:

```bash
make auth-doctor
```

If only the CLI checks fail, log in again on the host and run `make sync-auth`.
If a repository check fails, fix `GITHUB_TOKEN` access or the matching
`projects/<name>/project.yaml`.

### A repository cannot be cloned

Check that `GITHUB_TOKEN` can read the repository and that `repo:` is a GitHub
HTTPS clone URL such as `https://github.com/owner/repo.git`. Managed clones are
stored under `data/reference-repos/`.

## License

MIT License. See [LICENSE](LICENSE).
