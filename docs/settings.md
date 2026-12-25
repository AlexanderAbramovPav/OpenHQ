# Installation and settings reference

See [Quick start](../README.md) and [Domains](domains.md) for a private installation.

## What is installed

| Where | What | On upgrade |
|---|---|---|
| `~/.claude/skills/openhq/` | the engine (`scripts/hq.py`, a thin launcher of `scripts/hq_core.py`; standard library only), skill, references (tests stay in the kit checkout) | replaced; your edits are backed up first |
| `~/.claude/skills/openhq-retro/` | the weekly retro skill, `scripts/scope.py` (transcript stats), `scripts/lost.py` (report lines never routed), report template | same |
| `~/.claude/skills/openhq-setup/` | the wizard skill and `scripts/setup.py` | same |
| `~/.claude/openhq/` | permission deny lists for started agents, scouts and the sweep; the lead brief; the rules `advisor.md`, `deja.md`, `hindsight.md`; `server-watch/` ([server alarms](server-alarms.md), inactive until you copy it to a server); `hindsight/` (the `hs` client and an optional rebuild job, inactive until you turn them on) | the deny lists are replaced; the brief is yours |
| `~/.claude/hooks/hq-domain.sh` | Checks scoped file tools in private installations | replaced |
| `~/.claude/hooks/hq-memory-guard.sh` | PostToolUse hook: reminds to update `runbooks.md`, lints memory files | replaced |
| `~/.claude/hooks/hq-send-guard.sh` | PreToolUse hook: HQ never sends, posts, replies, comments or schedules through an MCP tool | replaced |
| `~/.claude/hooks/git-guard.sh` | optional global PreToolUse(Bash) hook: no commit or push with conflict markers, no commit that skips the pre-commit hooks | replaced; inactive until the wizard registers it |
| `~/.claude/openhq/backup/` | `hq-backup.sh` and a nightly plist (`docs/backup.md`) | replaced; inactive until you install the plist |
| `~/openhq/` (the HQ home, a git repo) | `CLAUDE.md`, `.claude/settings.json` (the hooks), `policy.toml`, `rules.own.toml` (your own rules), `runbooks.md` | **yours**: never overwritten; a changed template is written next to the file as `<file>.kit-new` |
| `~/.config/openhq/` | the install manifest, the chosen Python, the home path, the wizard answers, retro domains | the kit's |
| `~/.local/state/openhq/` | HQ's state: decisions, tasks, follow-ups, timeline, retros | created by HQ when it runs |

The HQ hooks are registered only in the HQ home's `.claude/settings.json`:
- SessionStart runs recall, prints the [rule packs](../skills/openhq/references/rules.md) in force and restores the active owner rules after compaction. Each output stays under the 10,000 characters that Claude Code passes on. PreCompact requests carryover and PostCompact measures it.
- UserPromptSubmit records corrections;
- Stop runs the watcher;
- PreToolUse checks file paths in a pinned installation and runs the send guard on MCP tools and the pipe guard on Bash (HQ reads the whole result of every `hq.py` write command, no backtick or `$(…)` runs inside `hq.py` text, `start`, `auto-cleanup` and `batch` get a 600 s Bash timeout);
- PostToolUse runs the memory guard.

Pinned installs pass the file guard to HQ-launched Claude tasks too. The only global hooks are the git guard and the task hooks, each only when you say yes to it in the wizard. The git guard runs before every Bash command in every session and refuses only a commit or push it would damage. The task hooks run at every compaction and resume, and print only in a session HQ started inside a task worktree: its brief, HQ's later messages and the HQ-RESULT contract. The kit changes `~/.claude/settings.json` and `~/.claude/CLAUDE.md` only for the answers you give in the wizard (the advisor, the optional tools' rules, transcript retention, the git guard, the task hooks). It backs both files up first, and `--uninstall` reverts them.

## Session and retention settings

| Setting | Where | Value | Why |
|---|---|---|---|
| `idleCompaction` | the HQ home's `.claude/settings.json` (the template sets it) | `false` | HQ's session waits a long time between turns in watch mode; compacting it while idle drops the working context for no gain |
| `cleanupPeriodDays` | `~/.claude/settings.json` (the wizard offers it) | `36500`, or at least `365` | Claude Code deletes transcripts after 30 days by default; the retro and deja read them. Never `0`: that turns transcripts off |
| `autoCompactWindow` / `CLAUDE_CODE_AUTO_COMPACT_WINDOW` | the HQ home's `.claude/settings.json` `env`, if you want it | a token count that fits your model's context | a long HQ session then compacts at a predictable size. The right number depends on the model, so the kit does not set it |
| `ANTHROPIC_API_KEY` | not set for headless jobs | unset | an API key takes precedence over your subscription login and bills per token (`docs/scheduling.md`) |

## Safe defaults

- **Autonomy `approve`.** HQ answers agents' questions and gives one-time approvals for actions that stay inside the agent's own worktree (reads, edits there, tests, builds, local commits). Pushes, `gh api` writes, `curl` with data, pipes into a shell, `sudo`, edits outside the worktree or under `~/.claude`, `~/.ssh` and shell rc files, and any dialog in a session HQ did not start always go to you. Interrupts and new agents need you too. Set it per repo in `policy.toml`: `full`, `approve` or `brief` (report only). A missing autonomy means `approve`; an unreadable `policy.toml` makes HQ fall back to report-only and tell you on the first screen.
- **Agents run with permission prompts on.** `agent_bypass = false`: every agent HQ starts still asks before risky tools, and HQ forwards those prompts to you unless autonomy allows a one-time local approval. You can turn bypass mode on per repo, at your own risk.
- **Read-only runs are enforced, not requested.** Scouts (`--shape scout`) and headless sweeps start with deny lists (`~/.claude/openhq/*-deny.json`) that block pushes, commits, merges, PR and issue writes, `gh api` writes, POSTs and edits in every permission mode. The sweep also gets an allowlist of read commands only. A scout can still run interpreters, so the deny list alone cannot confine it. Add your own rules there.
- **GitHub is off until you turn it on.** `[adapters] github = true` (the wizard asks) enables the PR inbox, the sweep and idle-PR pings. A sweep `ACT` line becomes a decision for you, never an agent started on its own.
- **Auto-cleanup is off.** When you turn it on, it removes only finished workspaces whose work is merged or reviewed; ignored files that look like work (`.env`, data, notes) block it.
- **Nothing is posted to GitHub unless you say so.** Reviews go to a local report by default (`[github] post_reviews = false`). Idle-PR pings are drafted, then wait for your yes.
- **Headless runs (the sweep) never bill an API key.** `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_BASE_URL` are removed from their environment, so they use your Claude login. One exception: an `apiKeyHelper` in your `~/.claude/settings.json` still applies to them. If you have one and don't want the sweep billed to that key, turn the sweep off (`[schedules.github-sweep] enabled = false`).
- **HQ never sends a message itself.** The send guard in the HQ home denies every MCP tool whose name sends, posts, replies, forwards, comments or schedules (a chat, mail or tracker server you add later included). HQ gives you the text in a code block and you send it. To let one tool through, add its full name to `HQ_SEND_ALLOW` in the HQ home's settings `env`.
- **Agent starts check the Mac first.** `hq.py start` refuses when free disk is below `[resources] min_free_gb` (15 GB), and, unless `--force-resources`, when resource checks or Orca readiness fail. Low disk is a `disk_low` item in the briefing.
- **Two-way doors only.** `[act_and_report]` lists what HQ may do and report afterwards. Check the applicable grant before a push, merge, post, deploy or deletion. A `never` entry needs an explicit owner decision.

## Optional and external components

- **Adapters other than GitHub.** Mail, chat, issue trackers and calendars are not included. `docs/adapters.md` describes the extension points.
- **Accounts.** HQ uses one Claude login, the one Orca runs.
- **deja, Hindsight, Firecrawl, context-mode, browser QA and the advisor model.** All optional, and not installed by the kit.

## Uninstall

```sh
./install.sh --uninstall                 # remove what the kit installed; your edited files stay
./install.sh --uninstall --purge-state   # also delete HQ's state (~/.local/state/openhq)
```

Uninstall also does the following:
- restores files that the kit backed up;
- reverts the wizard's edits to `~/.claude/settings.json` and `~/.claude/CLAUDE.md`;
- removes the HQ home's git repo when none of your files are left in it.

## Installed commands

Run these from the HQ home. Add that folder to PATH to use `openhq` without `./`.

| Command | Behavior |
|---|---|
| `./openhq pause --reason "Maintenance"` | Suppress starts, queued dispatch and OpenHQ schedules. Stop requests use the normal idle-pane relay. Independent launchd jobs remain separate. |
| `./openhq resume` | Release the pause. Use `resume --task T1` separately to reconnect a lost pane. |
| `./openhq queue add --repo repo-a --text "Fix the parser" --owner-quote "Queue the parser fix"` | Store an approved row. Add `--user-asked` for immediate P1. Use `--lane important --route strong --big` for a standalone feature. Only explicitly noncritical work can use cheaper executors. |
| `./openhq queue list` | Inspect rows, capacity holds, batches and active sessions. Review a proposed batch once, run the usual guarded start or send, then `queue link --id Q1 --task T1` for each included row. |
| `./openhq queue ready --id Q1 --owner-quote "Schedule it"` | Release a waiting row to the watcher. Answer aging decisions with `queue keep`, `drop` or `now` using the same flags. The default review interval is 14 days with seven more days for a response. |
| `./openhq note --rule --gate start --text "Verify capacity before starting"` | Measure the named action after seven days. Record custom observations with `note --gate start --gate-event false-positive --text "evidence"`. Replace false-positive with pass or refused as appropriate. |
| `./openhq rule-changes --json` | Inspect dates and verdicts. A confirmed false positive signals harm. Refusals without repeats suggest benefit. Repeated corrections despite passes suggest no effect. Other evidence needs a decision. Resolve with `note --verdict helped --about R1`, using hurt or none as appropriate. |
| `./openhq queue estimates --repo repo-a` | Median and p80 by task shape from local completed tasks. Supply measured `--agent-hours` and `--human-wait-hours` on task close. Execution and handoff are elapsed hours. Missing measurements stay absent. |

Set `[queue] routes_file` to a private copy of [the routing template](../templates/queue.example.toml). Replace synthetic numbers with measurements. Each pool can use a `usage_file` with JSON fields `used_5h` and `used_week` in percentage points. Readings older than 30 minutes close that pool. The watcher surfaces a ready batch as a scheduled action when eligible capacity returns. HQ uses the indicated login in the matching host context and respects existing agent and approval gates.

For task costs, `[monitor] usage_file` accepts a status-line JSON file with `five_hour` and `seven_day` objects containing `used_percentage` and optional `resets_at`. Limit changes are login-wide and may include concurrent work. The transcript count includes input, output and cache tokens. Keep source files inside the domain.

The prompt hook records the host's `provenance` field (typed, dictated or pasted), paste metadata or unknown in `owner-messages.jsonl`. A host without provenance must obtain direct confirmation for sensitive actions. The decision guard checks captured answers. Host permissions remain necessary for external actions.
