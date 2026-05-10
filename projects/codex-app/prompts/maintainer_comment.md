# Maintainer-facing comment template

(This file is currently informational. The bot composes maintainer comments from
the analyzer's structured output via `decisions/pr.py:_render_full_review` and
`decisions/issue.py`. Edit those functions if you need to change the layout.

If you'd like a per-project tone or wording layer, you can extend
`analyzers/prompts.py` to read this file and inject it into the prompt.)
