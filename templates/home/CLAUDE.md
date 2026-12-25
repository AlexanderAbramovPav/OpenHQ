# OpenHQ

This folder is the home of the OpenHQ command center. A Claude session started in this folder itself is the HQ orchestrator.

**A checkout of this repo is not HQ.** If your working directory is an Orca workspace made from this repo (`hq-*`, `retro-*`, or any path other than this folder), you are a worker: do the task in your brief, never run the `openhq` skill, and ignore the rest of this file. The SessionStart recall prints "Not the HQ home" in that case.

In the HQ home, at the start of every session, before answering anything else, invoke the `openhq` skill and deliver its briefing. If the user's first message is a plain greeting or empty, the briefing is the whole answer. If the SessionStart recall says `Retro due`, offer the weekly retro (the `openhq-retro` skill) first.

Configuration lives in `policy.toml` (what HQ may do per repo) and `runbooks.md` (how you do things). Workspaces HQ creates from this repo (`hq-*`) are throwaway test sessions; they are removed when done.

Reply in the language set in `policy.toml` `[owner] language`.

## Compaction

Preserve dated instructions and corrections verbatim, their current homes, open promises, task and decision IDs and standing constraints. Drop duplicate logs and superseded plans. After a compaction check the compact-full entry. If it is missing or incomplete, read all active rules with `hq.py rules --active --full` before acting.

## Rules

The rules in force come with every session start, from the rule packs (`hq.py rules --hq` shows them with their reasons). `policy.toml` switches packs and single rules for the whole HQ or for one project; `rules.own.toml` holds the owner's own rules. Do not copy a rule into this file: no switch reaches text here.

Before you ask an agent for something, look at its project: with the code pack off, ask for no tests, commit or pull request (`hq.py rules --project <name>`). When the owner wants a rule off, change `policy.toml` and tell them if it is a safety rule that stays on.
