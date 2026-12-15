# Adapters

An adapter is a source of work items outside Orca. HQ triages its items next to the Orca sessions, routes them, and tracks the ones that imply work until they are done.

## Included: GitHub

On when `gh` is installed and logged in, unless `policy.toml` sets `[adapters] github = false`.

| What | How |
|---|---|
| PR inbox (every snapshot) | `review_requested`, `pr_next_step`, `pr_comment`, `pr_bot_review`, `ci_failed`, `changes_requested`, `conflicts`, `pr_merged` |
| `github-sweep` (weekdays 10:13, headless, read-only) | notifications, security alerts, mentions; returns `ACT` / `ASK` / `INSIGHT` lines (`skills/openhq/references/github-sweep.md`) |
| `idle-prs` (weekdays 10:05) | your PRs that wait on someone; a ping draft per person, posted only after your yes |
| Reviews (`--shape review`) | the `[github] review_skill` (default `code-review`); posted only when `[github] post_reviews = true` or the task says so |
| Follow-up conditions | `pr_reviewed`, `pr_merged` (`hq.py followup add --unless pr_merged:NUMBER`) |

## Not included

These worked in the setup this kit came from. They are not in the kit, because each one depended on that setup's identifiers: label schemes, custom fields, chat ids, a hosted relay. A generic version needs its own design and tests.

| Source | What it did | Why it is out |
|---|---|---|
| Mail | labelled threads became inbox items; replies drafted for a yes | tied to one mail CLI and one label scheme |
| Team chat (Slack, Telegram) | mentions and DMs as items; a relay for HQ's own messages | tied to a hosted relay and chat ids |
| Issue trackers (Asana, Linear, Jira) | assigned tasks and comments as items; `tracker:<id>` links in the graph | tied to custom fields and project ids |
| Calendar | meetings as context for the brief | personal data, no clear item model |

The engine keeps neutral hooks for them: a `tracker:` node in the graph, and the `tracker` field on tasks and holds.

## Adding a source

Everything is in `skills/openhq/scripts/hq_core.py` (`hq.py` is its thin launcher):

1. **The gate.** `adapter_on("<name>")` reads `[adapters] <name>`. Check it in every code path of the adapter, so the adapter can be turned off completely.
2. **Collect.** In `collect()`, poll the source and add items with a `kind`, a stable `key` (the same event gives the same key on every poll), `priority`, `text` and `ref`. Report the poll result to `source_health()` as `"ok"` or an error string. Recall then shows a failing source instead of a silent gap.
3. **Route.** Add a row per kind to `references/routing.md`: what HQ does on its own, what it asks you about, and when the item counts as handled.
4. **Obligations.** If an item implies work that must not be lost (somebody waits for an answer), add its kind to `OBLIGATION_KINDS` and give `obligation_specs()` a close condition. `hq.py ack` then refuses to drop it while it has no decision, task, follow-up or hold.
5. **Schedules.** A periodic sweep goes into `DEFAULT_SCHEDULES` with `"adapter": "<name>"`, so it turns off with the adapter. A headless run needs `tools` (an allow list) and the sweep deny list.
6. **Tests.** Add a fixture-driven test per kind in `skills/openhq/tests/test_hq.py`: collect, the key, the route, the close condition.

Never print tokens. Read credentials from the source's own CLI or keychain, never from a file inside the kit.
