# Memory

HQ keeps three kinds of memory. Each has one home.

| Kind | Where | Written by | Read by |
|---|---|---|---|
| **Facts and rules** | Claude Code memory files: `~/.claude/projects/<project>/memory/*.md`, one fact per file, with frontmatter and `MEMORY.md` as the index | the agent, during work and after a correction | every session of that project |
| **HQ's ledger** | `~/.local/state/openhq/`: decisions, tasks, follow-ups, holds, obligations, the timeline | `hq.py` only | `hq.py recall` at every HQ session start |
| **Runbooks** | `~/openhq/runbooks.md`: the current command for each recurring chore (`## key`, then owner, where, stale, source, since) | you, or an agent after the memory guard reminds it | HQ, before it relays a command to you or an agent |

## Rules that keep memory useful

- **One fact per file.** Update the file that covers the fact instead of adding a second one. Delete a memory that turned out to be wrong.
- **Say where a fact comes from and when it was checked.** Add a `source:` line and a `verified: YYYY-MM-DD` line to facts that can go stale: commands, versions, owners. `hq.py memory-lint <file>` flags:
  - a missing `verified:` line;
  - a command that contradicts `runbooks.md`;
  - two memory files about the same issue.
- **The memory guard hook** (`~/.claude/hooks/hq-memory-guard.sh`, registered in the HQ home's settings only) runs that lint when a memory file is written. It also reminds the agent to add a `runbooks.md` entry when it writes a helper script under `~/.local/bin` or `~/.claude/hooks`.
- **Corrections become rules, and rules get verdicts.** When you correct HQ, the UserPromptSubmit hook records the correction. The weekly retro asks whether each new rule helped, hurt or changed nothing (`hq.py rule-changes --open`), and records your verdict. A rule that hurt becomes a removal candidate.
- **No secrets in memory.** Never write tokens, passwords or keys. Write where to find them instead.
- **Don't save what the repo already records.** Code structure, git history and a project's CLAUDE.md are already there.

`skills/openhq/references/memory.md` and `references/self-learning.md` have the engine-side details: the weekly drift check, stale-memory insights and rule verdicts.
