# How one HQ works

Each copy of this loop has one owner, one policy and one domain. The owner sees a short decision list. Agents see a task brief, its scope and the conditions for finishing.

```mermaid
flowchart TD
    Owner[Owner] -->|requests and answers| HQ[HQ session]
    HQ -->|Waiting for you and named results| Owner
    subgraph Local["One private domain"]
        Poll[Watcher and snapshot] -->|deduplicated events| HQ
        HQ -->|proposed action| Gate[Domain, policy, holds and approvals]
        Gate -->|permitted start or send| Host[Orca adapter]
        Host --> Agent[Worker in a worktree]
        Agent -->|result and report| Poll
        Host -->|pane and workspace status| Poll
        Gate -->|decisions and refusals| Store[(Local ledger and journal)]
        HQ <-->|ack, close, recall| Store
        Store -->|rebuild| Index[Graph and optional recall index]
        Watchdog[Optional watchdog] -->|health and overdue slots| Poll
    end
    GitHub[Optional GitHub adapter] -->|reviews and checks| Poll
```

## Trace a request

1. The owner asks for a regression test. HQ checks the repo card, matching holds, existing work and available capacity. It starts one worker with a checkable brief. A worktree and a terminal handle identify the run.
2. The worker reports a local commit and its test command. The watcher correlates the result with the task and wakes HQ. For PR delivery, HQ also verifies the PR and checks. A failed source stays visible.
3. HQ verifies evidence, routes each remaining step and closes the task. The reply names the result. The synchronous Stop hook checks delivery. The asynchronous Stop hook parks the watcher again.
4. After compaction, the ledger restores open work. The rule packs and the active owner rules arrive in separate SessionStart payloads. A derived search hit always leads back to the original record.

## Where to make changes

| Concern | Entry point |
|---|---|
| Install, settings and upgrades | [installer](../installer/install.py), [setup wizard](../skills/openhq-setup/scripts/setup.py), [home template](../templates/home/) |
| Identity of the private environment | [domain checks](../skills/openhq/scripts/hq_domain.py), [deployment guide](domains.md) |
| Rule packs and switches | [catalogue](../skills/openhq/rules.toml) and [resolver](../skills/openhq/scripts/hq_rules.py). `task_brief` and `pack_rules_text` in the engine use it. |
| State and actions | [engine](../skills/openhq/scripts/hq_core.py) via the thin launcher. Look for `collect`, `locked_state`, `cmd_start`, `cmd_task` and `cmd_hook_rules_start`. |
| External readers | [archive reader](../skills/openhq/scripts/hq_records.py), [retro](../skills/openhq-retro/), [rebuild](../templates/hindsight/rebuild.py) |
| Host integration | [adapter guide](adapters.md), [fixture](../skills/openhq/tests/fixtures/sample-orca.json), [fake CLI](../skills/openhq/tests/fake_orca.py) |

## Porting to another host

Start read-only. Map workspace, repo, agent, terminal and turn IDs to stable local IDs. Implement the reads of `LiveSource` against a fixture first. Reject mixed domains **before** returning data to the model. Check that the same event twice yields one question, and a failed poll reports incomplete coverage.

For writes, replace Orca-specific create, read, send, receipt and resume calls too. Verify the destination is idle, still belongs to this task and has an empty input buffer. Treat an uncertain receipt as unknown and reconcile before retrying. Replace Stop with a supervisor that starts one watcher per domain and delivers an idempotent wake. Use the same result and rule contracts. Keep cleanup off until your host can demonstrate worktree ownership, merge evidence and absence of unsaved work.
