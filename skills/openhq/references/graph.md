# Entity graph

Read before answering "what is blocked / what waits on X / when did that start".

The snapshot also updates the **entity graph** (`~/.local/state/openhq/graph.db`, built by code from the collectors, no LLM): PRs, workspaces, people (`[people.<alias>]` in policy.toml), decisions, follow-ups, milestones, with dated edges (`review_requested`, `reviewed`, `assigned`, `stacked_on`, `in_milestone`, `owned_by`, `about`, `waits_on`). An edge that stops holding gets an end date; nothing is deleted. Use `hq.py graph blocked` (what waits on whom, since when), `graph who <person>`, `graph show <#PR|D73|F9>` and `graph release` (the nearest milestone: what each PR still needs).

**Holds** (`hq.py hold set|clear|list`) are standing constraints on a PR or task ("paused, keep draft", "don't ping"). They live in state, and only `hold clear` ends one. `graph show` prints a node's active holds first, then every decision whose text names it. `graph blocked` marks a wait on a held ref `[ON HOLD … don't ping]`. `decision open` refuses a proposal about a held ref unless `--ack-hold H<n>` is passed.
