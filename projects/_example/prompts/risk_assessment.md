## Risk bands

- **trivial** — purely textual changes that cannot break runtime behavior:
  - typos, comments, formatting, doc-only changes
  - lockfile bumps where pinned versions are unchanged in semver-major terms
  - dependency-update PRs from Dependabot for **minor/patch** bumps with green CI

- **low** — small, contained code change:
  - single-file or single-module bug fix
  - no public API changes, no schema/migration changes
  - covered by existing tests OR is itself a test addition

- **medium** — non-trivial code change:
  - touches multiple files / modules
  - introduces or modifies business logic
  - any database migration (even reversible ones)
  - changes to public API where backwards compatibility is preserved

- **high** — load-bearing or breaking change:
  - schema changes that drop columns / change types / remove tables
  - security-relevant code (auth, crypto, secrets, permissions, input validation)
  - breaking API change, semver-major dependency bumps
  - changes to CI/CD pipelines, infrastructure, or release process
  - removal of deprecated code paths still likely to be in use

- **needs-info** — you cannot judge risk without more information from the author:
  - unclear intent, missing context, references to external systems you cannot inspect

## Tie-breaking

If the PR straddles two bands, pick the **higher** band. The bot prefers a false positive on caution over an incorrect auto-merge.

## Things the bot will do with each verdict

- trivial / low + green CI + not a fork + no CODEOWNERS hit → may auto-merge.
- medium / high → labeled `autoreview/needs-human` and your review is posted to the PR.
- needs-info → your `questions[]` are posted to the PR author as a comment.

Be candid. The maintainer reads your `summary` and `risks` fields verbatim.
