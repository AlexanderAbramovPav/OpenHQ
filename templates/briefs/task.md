# Task · <short, unique title>

**Outcome** — <one observable change and who benefits>

**Scope** — <domain, repo, worktree, files allowed, excluded changes, outstanding holds>

Read the domain knowledge index and relevant topics before work.

**Evidence** — <reproduction, known facts, relevant prior work, process card and authoritative records>

**Delivery** — <scout report, local commit, existing PR or one new PR>. Identify the lead, reviewer, QA handoff and merger. List one-way actions requiring approval.

**Checks** — <exact test command, expected result and negative case for each item>. For UI changes include the host browser, before and after evidence and viewport.

**Budget** — <measured median and p80 agent hours by step kind, 5h and weekly share, human wait, approval or reset gate>

**Review** — <advisor requirement, brief corrections and assumptions>. Pass the same scope and root-cause rule to helpers.

Prove the cause of anomalies and fix them in scope. Log findings as you go. When compacting, preserve instructions, current checks and unresolved promises. Re-read the brief and relays. Finish background jobs before reporting.

## Report

- Delivered items and evidence for each check
- Root cause with file and line or reproducible command, plus the fix or blocker
- One REUSE line per durable insight and one NEXT line per remaining step. Repeat NEXT lines verbatim in the reply. Give each artifact path its own line.

```text
REUSE: <when the observation applies> — <evidence>
NEXT: <remaining action, owner fork or none with reason>
HQ-RESULT: done — <outcome and evidence>
```

For a blocked task, replace the last line with `HQ-RESULT: blocked — <gate and exact action needed>`.
