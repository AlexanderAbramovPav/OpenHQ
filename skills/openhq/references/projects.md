# Projects: lead status cards

Each repo has a project lead (template `~/.claude/openhq/project-lead.md`). HQ does not read the lead's workers. It learns a project's state only from the files the lead writes in `~/.local/state/openhq/projects/`:

- `<repo>.md`: the status card. Flat `key: value` lines, about 10 lines, rewritten every turn. `hq.py snapshot` parses it.
- `<repo>.dossier.md`: up to 40 lines, the cold-start card. HQ reads it only on demand. The snapshot does not parse it; it reports only its mtime (`dossier_mtime`).
- Other `<repo>.<topic>.md` files (for example an audit the card points to) are the lead's notes, not cards. A file is a card only when its stem has no dot, or when the stem is a `[repo.<name>]` in policy.toml.

## Card formats

v2 (current template):

```
updated: <YYYY-MM-DD HH:MM | ISO>
state: active | idle | blocked | stale
needs_owner: none | <one line: the decision, options, recommendation, by when>
shipped: none | <PR URL | PR #N | #N | commit sha> [ci:green], comma- or ;-separated (commas inside (…) do not split)
running: <n> (<short names>)
decided_alone: none | <pointer>
spend: <free text>
next: <the next step and when>
propose_shared: none | <one line>        (optional)
```

v1 (the pilot's first card): `updated, running, blocked, needs_owner, shipped_since_last, memory_changes, next`. HQ normalises it to v2: if `blocked` is not `none`, the state is `blocked`, else `active`; `shipped_since_last` becomes `shipped`. A card is v1 when it has a v1-only key (`blocked`, `shipped_since_last`, `memory_changes`) and no `state` or `shipped`.

Required: `updated`, `needs_owner`, `shipped` (v1: `shipped_since_last`), `next`. Unparseable: `updated`, a v2 `state` outside the four values, a v2 `running` without a leading count. Each one goes into the row's `problems[]`.

## Registry (`~/openhq/policy.toml`, `[repo.<name>]`)

| Field | Default | Use |
|---|---|---|
| `truth` | none | `gh:<owner>/<repo>`: where `PR #N` and shas are checked. Without it, only full GitHub URLs can be checked |
| `stale_after_h` | 48 (`[default]` may set it too) | `project_stale` threshold |
| `domain` | none | required in a pinned home. Only the matching domain can be registered there. |
| `process` | none | text fields in `[repo.<name>.process]` appear in new briefs and a short task recall. Include merger, review chain, QA, authority and contact roles. |
| `budget_week_usd` | none | informational |

## Snapshot `projects[]`

One row per card: `repo, format, state, updated, age_h, needs_owner, shipped[], running{count,names}, next, dossier_mtime, problems[], verified`, plus `blocked, decided_alone, spend, propose_shared, truth, domain, stale_after_h, budget_week_usd`. `age_h` counts from the earlier of `updated` and the file's mtime, so a future `updated` cannot hide a dead lead. Each `shipped` item carries `link, pr, sha, slug, ci` and, after a check, `ok` and `why`.

`verified`: `true` means every claim was checked this poll and holds. `false` means at least one claim failed. `null` means not checked this poll: a `--no-pr` poll, nothing shipped, no `truth`, or a gh error (listed in `errors[]`).

## Verification (`with_pr` polls only)

- PR claim: `gh pr view N --repo <slug>` (the existing `pr_ref` source). It holds only when the state is `MERGED`.
- Sha claim: `gh api repos/<o>/<r>/commits/<sha>` (a 404 or 422 means not found), then a check that the sha is on the default branch (`compare/<default>...<sha>` is `identical` or `behind`).
- A claim with no link fails without a gh call, on every poll.
- Results are cached in `state.json` `project_verify`: a confirmed claim for 7 days, anything else for 15 min. A `--no-pr` poll never calls gh. It reuses the cached verdicts whatever their age, so `project_claim_mismatch` items (and their decisions) survive the cycle's `--no-pr` re-snapshot; `verified` is `null` there.

## Attention kinds (workspace `project <repo>`, worktree id `project:<repo>`)

| Kind | P | When | Route |
|---|---|---|---|
| `project_needs_owner` | 1 | `needs_owner` is not none. Key = repo + hash of the text, so the same ask is not raised again after an ack | Needs you: the lead's ask, its options and recommendation |
| `project_claim_mismatch` | 2 | a `shipped` item without a link, a PR that is not MERGED, or a sha that is not on the truth repo's default branch | Needs you: ask the lead to fix the card or the claim. Never repeat the claim as shipped |
| `project_status_invalid` | 2 | `problems[]` is not empty. Key = hash of the problems | Tell the lead which field to fix (one line). Needs you only if it repeats |
| `project_stale` | 3 | `age_h > stale_after_h` while `state` is `active` or `blocked`. Key = repo + `updated` | Background. Check that the lead is alive (`hq.py peek`) before you propose a restart |

## Cold start (HQ with an empty context)

1. Registry: the `[repo.*]` tables in policy.toml (`truth`, `stale_after_h`, `domain`).
2. Status cards: `projects[]` from `hq.py snapshot` (one line per project).
3. Verify `shipped`: run a snapshot with PR polling on (not `--no-pr`), and trust only rows whose `verified` is `true`.
4. Dossiers: open `<repo>.dossier.md` only for projects that have `needs_owner`, are `blocked`, or are stale.

## A smaller start context per repo (`[mcp]`, `[mcp.connectors]`, `[task_memory]`, `[skill_listing]`)

Every Claude agent HQ starts loads the login's MCP servers, its plugins' MCP servers, its claude.ai connectors and the whole skill listing, and an agent in a worktree of the HQ home's repo also loads HQ's memory index: tool schemas and descriptions in the first request of a task that uses a few of them. These four policy tables trim that per repo. All are off until you add them. While none applies, `start` types the plain deny file as before; otherwise it types one generated `--settings` file under `~/.local/state/openhq/mcp/` (the deny file plus the limits; two `--settings` flags do not merge). Its name holds a hash of its content, so a running task keeps the file it started on, and the task records the limits as `mcp`. Only new starts change.

```toml
[mcp]
enabled = true                 # the server limit below; without it every server loads
default = ["context-mode"]     # MCP servers every agent keeps: user-scope ones (~/.claude.json mcpServers) and
                               # the plugins named below; every other user-scope server is denied
plugins = { playwright = "playwright@claude-plugins-official" }  # plugins whose MCP server HQ may switch off
                               # (name -> plugin id): disabled for an agent unless its name is kept
known_connectors = []          # claude.ai connectors the login lists but never connected (names without
                               # "claude.ai "): denied by name too when [mcp.connectors] keeps some

[mcp.repo]
web-app = ["playwright"]       # extras one repo's agents keep

[mcp.connectors]               # claude.ai connectors; its own switch: without this table every connector loads
default = []                   # kept by every agent
web-app = ["Sentry"]           # kept by one repo's agents; "*" keeps them all
                               # none kept: ENABLE_CLAUDEAI_MCP_SERVERS=false (a connector added later stays off);
                               # some kept: every other connector the login ever connected is denied by name

[task_memory]
repos = ["my-hq"]              # auto-memory off in these repos' agents (autoMemoryEnabled false)
rules = ["secrets-first"]      # memory files whose MEMORY.md line goes into every such task whole

[skill_listing]
repos = ["*"]                  # "*" = every repo; `skip = ["web-app"]` leaves one out
budget_chars = 15000           # SLASH_COMMAND_TOOL_CHAR_BUDGET: the skill listing's size
max_desc_chars = 250           # skillListingMaxDescChars: each description cut to this
name_only = ["slides"]         # skills listed by name only; a value the deny file sets wins
```

- **`[task_memory]`** is for a repo whose worktrees share the HQ home's project memory (the HQ home's own repo): its agents would load HQ's whole `MEMORY.md` index. With auto-memory off, `start` writes `briefs/<T>-memory.md` beside the brief, and the brief tells the agent to read it first. The file holds the `rules` files' index lines whole, every other file by name (a file the index lists twice appears once), the memory dir to grep and how to record a fact. Leaving auto-memory off also drops Claude Code's own memory section, so the file covers that too.
- **What a task really uses:** pick the lists from your sessions' tool calls. A server an agent needs and does not have shows up as a missing tool in its result; add it to the repo's list.

## Cost of a task

`hq.py task usage --id T62` prints the tokens the task's worker spent: input, output, cache read and cache write, plus the number of requests and transcript files. The snapshot shows the same data as `tasks[].usage`. The source is every Claude transcript in `~/.claude/projects/<worktree path with each non-alphanumeric character as "-">/`, `subagents/` included. Only assistant records at or after the task's `created_ms` count, and one API request counts once. Each file's parse is cached by size and mtime in `usage_cache.json`, and a file that grew is read only from where the last parse stopped.

## Add a project

1. Open the repo in Orca once (it must show up in `orca worktree ps`). The Orca repo name is the key below.
2. Add a table to `~/openhq/policy.toml` (or run `/openhq-setup` again and answer "add a project"):

   ```toml
   [repo.web-app]
   autonomy = "approve"          # full | approve | brief
   escalate = ["deploy", "prod"] # regexes: a permission prompt that matches always goes to you
   continue = ["ci_failed"]      # item kinds HQ may act on as if autonomy were full
   merge_own = false             # true: the repo's own agent merges and ships its PRs
   # pre_merge_gate = "`docs/ship.md` step 3"  # merge_own: where the repo's own CI wait before a merge is written
   # draft_ci_gates = ["-required$"]  # regexes of aggregate check names that fail at once when CI skips a draft:
                                      # on a DRAFT whose only red checks match, no "CI failed" (a real job still counts)
   # switch_model_to = ["opus"]       # Claude Code's "Switch model?" dialog: targets HQ may pick on its own
   # switch_model_never = ["haiku"]   # targets refused even with --force (e.g. a model kept for advisor calls)
   deploy_branch = "main"
   pr_bases = ["main"]
   # truth = "owner/web-app"     # GitHub repo the lead's `shipped` claims are checked against
   # stale_after_h = 48
   ```

   A repo name with a dot or a space is quoted: `[repo."my.app"]`. Unquoted, TOML reads `[repo.my.app]` as a table `my` with a sub-table `app`, and HQ reports it as a policy problem. Booleans are `true`/`false` without quotes. A missing `autonomy` means `approve`, an unknown one means `brief`. When `policy.toml` cannot be read at all, HQ uses the last good copy (else report-only, no auto-cleanup, no GitHub) and puts `POLICY PROBLEM` first on the screen until you fix it. Edits take effect on the next poll; no restart.

3. Optional: a project lead. Start one agent in the repo's main checkout with `~/.claude/openhq/project-lead.md` as its brief (`hq.py start --worktree-id <main checkout> --shape ship --deliver none --title "<repo> lead" --task "Act as the project lead per ~/.claude/openhq/project-lead.md" --done "the status card exists"`). It writes `~/.local/state/openhq/projects/<repo>.md`; HQ reads only that card.
4. `hq.py snapshot --format cycle`: the repo's workspaces now carry its autonomy.
