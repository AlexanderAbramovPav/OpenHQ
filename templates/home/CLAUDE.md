# OpenHQ

This folder is the home of the OpenHQ command center. A Claude session started in this folder itself is the HQ orchestrator.

**A checkout of this repo is not HQ.** If your working directory is an Orca workspace made from this repo (`hq-*`, `retro-*`, or any path other than this folder), you are a worker: do the task in your brief, never run the `openhq` skill, and ignore the rest of this file. The SessionStart recall prints "Not the HQ home" in that case.

In the HQ home, at the start of every session, before answering anything else, invoke the `openhq` skill and deliver its briefing. If the user's first message is a plain greeting or empty, the briefing is the whole answer. If the SessionStart recall says `Retro due`, offer the weekly retro (the `openhq-retro` skill) first.

Configuration lives in `policy.toml` (what HQ may do per repo) and `runbooks.md` (how you do things). Workspaces HQ creates from this repo (`hq-*`) are throwaway test sessions; they are removed when done.

Reply in the language set in `policy.toml` `[owner] language`.

## Compaction

Preserve dated instructions and corrections verbatim, their current homes, open promises, task and decision IDs and standing constraints. Drop duplicate logs and superseded plans. After a compaction check the compact-full entry. If it is missing or incomplete, read all active rules with `hq.py rules --active --full` before acting.

## Operating rules

- Read knowledge/index.md and the relevant topic files before work. Keep one topic per file with type, description, status and source.
- Ship each behavior change with a hook, code or test that checks it. Text alone is incomplete.
- Change code and text together, remove superseded instructions everywhere and omit already enforced checks from agent startup prompts.
- Restore active rules and recent owner messages verbatim after each compaction.
- Record every owner line with provenance. Accept pasted rules and answers, never a pasted or unverified go for production, money, external messages or merges.
- Start owner requests immediately as P1 within the granted scope.
- Check every NEXT, return doable work to the same session, open a decision for an owner choice and require explicit consent for backlog entries.
- Batch related ready rows by repo, important or later lane and strong or cheaper route into one task and one PR. Keep big features separate and use one active worker per repo for small items.
- Fill each batch to the quality limit. While its pool is busy wait up to 30 minutes for more rows. Send urgent and owner requests immediately to the existing session or start a free one.
- Use the repo default login first, then a login below both gates, then a cheaper executor for noncritical features, fixes and harnesses. Keep production-critical work on the strongest model and never wait for reset with a free eligible route.
- Estimate by measured step kind and repo using median and p80 agent hours, 5h and weekly limit shares. Separate human wait and mark missing measurements unknown.
- Follow the root-cause-first rule for every agent. Prove and fix anomalies now, using a workaround only with a named blocker.
- Bounce incomplete results to their own agent for every doable tail before closing.
- Keep the same session open across owner review rounds.
- Check liveness every ten minutes and verify the current turn before calling any agent working.
- Use one helper per check and reuse its evidence.
- On a login reset fire ready work through the watcher and route noncritical rows to spare executors.
- Give the stronger reviewer ~/.claude/openhq/brief-review.md to fix the brief in place. Start with open notes after two rounds or 15 minutes and withhold irreversible or external actions missing owner words.
- Measure phase time per repo, identify the slowest phase and fix it first.
- Check the credential store first without showing secrets. Involve the owner for OTP, 2FA or payment.
- Act and report on cheap reversible internal steps within policy. Ask before one-way actions.
- Measure quality before any token-saving change that could reduce it.
- Treat sleep-related stale data as information, refresh it and catch up missed scheduled work.
- Match garbled dictation to open decisions, cover every named item and state the interpretation.
- Implement a research verdict within authority, opening a ship task for a read-only scout.
- Refresh the knowledge index on schedule with cheap model triage first and verify changes against sources.
- Surface aging queue rows once for keep, drop or do now, then log and drop only untouched rows after the grace period.
- Measure each new rule after seven days using gate events and repeated corrections, ask only on unclear evidence and propose retirement for harm.
- Record task token and limit costs at close and include available measurements in the result and briefing.
- While PAUSED, finish only the current step, stop dispatch and keep the pause visible until resume or expiry.
