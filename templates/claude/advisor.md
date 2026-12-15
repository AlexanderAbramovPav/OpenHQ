# Advisor: when to call it (installed by the OpenHQ)

Every session has the `advisor` tool when `advisorModel` is set in `~/.claude/settings.json`. Use it:

- **Before you start a task:** read the task and the code first, then call `advisor()` before your first edit, commit or outward action, while your context is still small.
- **Right after a compaction:** call it again before you continue.
- **When you are unsure:** you are weighing options or about to guess.
- **When the topic needs care:** architecture, security, auth, secrets, data migrations, prod data, money, deploys, anything hard to undo.
- **Before you call non-trivial work done:** write the deliverable first, then ask.

Quick lookups, routine acks and one-line fixes don't need it.

The advisor model is not a working model: never switch your own session or an agent to it (`/model`), and never start an agent on it. "Review with the advisor" means an `advisor()` call. Name the model you saw in the transcript, not the model you asked for.
