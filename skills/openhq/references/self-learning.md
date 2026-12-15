# Self-learning

Nothing below wakes HQ on its own: each part ends in a P3 item, an `INSIGHT` line or a retro question. HQ reads them in the next briefing or at the weekly retro.

This file lists the banned patterns, so the `banned_patterns` check skips it (`DRIFT_SKIP` in hq.py).

## A. Correction capture

- **Hook.** `hq.py hook-prompt` is a `UserPromptSubmit` hook, registered only in the HQ home's `.claude/settings.json`. It runs only when the cwd is the HQ home. It also marks the open decisions a prompt answers (`owner-contract.md`, "The user's answer is captured"), in its own guard, with a state lock it gives up on after 1.5 s (then it marks nothing and says so).
- **Cues.** It reads the first 300 characters of the user's prompt (`CORRECTION_CUES` in hq.py): "no," at the very start; anywhere: "wrong", "I told you", "you … again", "don't"/"do not".
- **Skipped prompts.** Machine prompts are never read: a prompt that starts with `<`, a skill body, `[from OpenHQ]` or `OpenHQ watch`.
- **What it records.** On a cue it writes one `correction` timeline entry (the first 200 characters, the cue) and prints one line: `correction noted (<id>): write/update the memory rule this turn, then hq.py note --rule --about <id> --text …`. The same text within 10 minutes is recorded once.
- **Safety.** It never blocks the prompt: exit 0 always, no network, timeout 3 s.
- **Verdicts.** Tag a new rule with the observed action using `note --rule --gate start`. The watcher measures it after seven days. Resolve unclear evidence with `note --verdict helped|hurt|none --about R1`. Retire harmful rules only with approval.
- **Records are not rules.** `note --rule --record permission|schedule|one-off` keeps the rule flag (`rules`, the compaction carry) but stays out of the verdict queue (`rule-changes`, `rule_verdict_due`); `rule-changes` prints how many it skipped. Timeline ids of new entries are unique (a crc clash or a double write takes a counter), so `--about <id>` never hits two entries.
- **Off switch.** Remove the `UserPromptSubmit` entry from the HQ home's `.claude/settings.json`.

## B. Banned-pattern drift (`banned_patterns`, weekly)

- `BANNED_PATTERNS` in hq.py holds the patterns: id, regex, scopes, why, topic. Starter rows: `cleanupPeriodDays: 0` (it disables transcripts), plain `git push` in brief templates, `gh pr merge` in HQ's own instructions.
- **Scopes.** `hq`: SKILL.md, `references/*.md`, the HQ memory dir and the HQ home policy. `global`: `~/.claude/*.md` and `~/.claude/settings.json`. `briefs`: `~/.claude/openhq/*.md`. Backups (`*.bak*`) are skipped.
- **Allow-context.** A hit is not reported when its own sentence carries a ban word (never, not, no longer, banned, removed, instead of, disabled, …). A memory file whose `description:` bans the same topic is the rule itself.
- **Superseded rules.** A note that a later one replaced (`hq.py note --supersedes <id>`) adds its distinctive `code spans` and «quotes» to the table, so an old command that comes back is found. Write the old command in backticks when you supersede it.
- **Output.** One `INSIGHT [banned_patterns] <file>:<line> [<id>] …<snippet>… — <why>` per hit, at most 40.

## C. Memory facts to re-verify (`memory_verify`, weekly)

A memory file that names a path, a command on PATH or a LaunchAgent label that no longer exists, or that has no `verified:` date for 30 days, becomes one `INSIGHT [memory_verify]` line. HQ lists them; the user (or an agent with a brief) fixes the file.

## D. Rule suggestions

`hq.py suggest-rules` turns repeated manual approvals and repeated `send`/`start` refusals into narrow policy.toml lines (printed, never written). The P3 `rule_suggestion` item shows at most weekly.

## E. The weekly retro

The `openhq-retro` skill closes the loop: it asks the user how the week went, ranks candidate changes from the corrections, refusals, rule verdicts and the retro-fix follow-ups due, turns each accepted one into a decision, starts an agent to apply it, and books a `retro-verify:` follow-up that checks the fix N days later. The `retro-reminder` schedule and the SessionStart recall bring it up when it is due.
