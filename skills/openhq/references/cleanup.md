# Cleanup (details)

Read before running `hq.py cleanup plan|apply|hold` or writing the daily cleanup decision.

Finished workspaces are cleared in one batched decision per day (the `cleanup` schedule), never one by one in the middle of work.

1. `hq.py cleanup plan` (read-only) lists every Orca workspace as `{id, workspace, tier, reasons_ok, blockers, removable}`. A workspace is only ever a candidate when **all** of these hold:
   - it lives under Orca's workspaces root (`~/orca/workspaces`, override `OPENHQ_WORKSPACES`);
   - it is not a main checkout, the HQ home or under a protected root (`OPENHQ_PROTECTED`, colon-separated), is not pinned in Orca, and is not in the repo's `cleanup_keep` (policy.toml) or on hold (`hq.py cleanup hold --path P --until "YYYY-MM-DD HH:MM"`);
   - no agent is working, waiting or monitoring there, and there was no real activity for 60 min;
   - no running HQ task and no open decision points at it;
   - the tree is clean, nothing is on no remote (a merged PR whose head is HEAD counts as pushed), and no stash entry names the branch;
   - no open PR is based on the branch;
   - there is no orca.yaml archive hook;
   - no ignored file looks like work: `.env*`, data files, notes, anything outside build output and caches (`git status --ignored`). HQ never runs a script from the worktree to tear it down.
2. Tiers:

   | Tier | When | Apply |
   |---|---|---|
   | `merged_clean` | its PR was merged or closed at least 2 h ago | auto-cleanup, or with the user's go |
   | `review_done` | a `review-*` worktree whose review is posted, or whose PR closed | auto-cleanup, or with the user's go |
   | `hq_throwaway` | an `hq-*` workspace of the HQ home, or one whose HEAD adds nothing to the home's default branch | auto-cleanup, or with the user's go; dirty only with `--force-throwaway` |
   | `pushed_clean_idle` | clean tree, HEAD on its remote branch, at the tip of the remote branch it tracks under another name (`@{u}` under `refs/remotes/`; a local upstream never counts), or in the remote's default branch (`origin/HEAD`), no activity for policy `workspace_idle_h` (default 6 h) | with the user's go |
   | `launch_failed` | a worktree that holds nothing but failed starts: every HQ task in it ended `launch_failed` (or abandoned on its launch and not revived), or no task names it and it is Orca's `X-<n>` twin of a folder X an HQ task of that repo named, made after that task began (a retried create). No PR, clean, HEAD adds no commit to its base, and the deep facts (ignored work files, `git ls-remote` HEAD on origin) pass; the Orca shell's own cwd does not block, the quiet-time, agent and running-task blockers still apply. After `workspace_idle_h` the same folder is `pushed_clean_idle` as before | with the user's go; not in auto-cleanup (`AUTO_CLEANUP_TIERS`) |
   | `sibling_merged` | a git worktree next to a main checkout, outside Orca: clean, its PR merged ≥ 2 h ago, idle for `workspace_idle_h`. Removed with `git worktree remove` (no `--force`) | with the user's go |
   | `stray_clean` | a folder under the workspaces root that Orca does not know, and a git worktree of a main checkout: clean, nothing unpushed, no stash, no open PR on or based on its branch, no ignored work files, no process or Orca terminal in it, `git ls-remote` confirms HEAD on origin, quiet for `stray_idle_d` (default 7 days), and no HQ task, decision, follow-up or hold names it. Removed with `git worktree remove` (no `--force`). Other unknown folders are only listed (`unregistered_dirs`). While Orca lists no workspace at all, no folder is assessed | with the user's go; never auto-cleanup |
| `idle_long` | idle 3+ days with no merged PR | only when the user says so: `--include-idle`; or auto-cleanup when `idle_long_auto_d` is set (below) |

3. Put the `removable: true` rows in **one** decision: a table (id · workspace · tier · why), with the proposal `hq.py cleanup apply --ids C…,C…`.
4. On "go N": `hq.py cleanup apply --ids …` re-checks everything. Each removal journals path, branch, head and PR to the timeline first, so the branch can be restored, then runs `orca terminal close --worktree path:P --all` and `orca worktree rm` without `--force`. Report what was removed and what was refused, and why.
   `orca worktree rm` exits non-zero when a removal fails (Orca 1.4.245 or newer); `cleanup apply` stops there and reports the step in `failed_at`.

## Auto-cleanup

Every run is a detached `hq.py auto-cleanup` process: the parked watcher spawns one at most once an hour, and `snapshot` / `ack` spawn one when none ran for 2 h (HQ busy in turns, so the watcher never parked). A run waits minutes on deletions, so it never runs inside a watcher poll or an HQ turn. Runs hold `~/.local/state/openhq/auto_cleanup.lock`: two never overlap, and a manual `cleanup apply` refuses while a run deletes. Output goes to `auto-cleanup.log` in the same folder. `hq.py auto-cleanup [--dry-run]` runs it by hand; `--dry-run` also prints the whole queue in budget order.

- **Terminals.** It closes a shell with no agent and no output for `shell_idle_h` (3 h), and an agent pane that is idle for `agent_idle_h` (2 h) with an unchanged input line, no dialog, and finished work (its HQ task closed done, or its PR merged/closed, or in review after `HQ-RESULT: done`). Never a pane with an open HQ task, an open decision or follow-up naming it, or uncommitted changes; never a main checkout, the HQ home, a protected root, a pinned or `cleanup_keep` workspace, or HQ's own pane.
- **Workspaces.** `cleanup apply` on the `removable: true` rows of the auto tiers that have been quiet for `workspace_idle_h`, within a size budget per run: smallest first until the run removed `max_remove_gb` (6) or `max_removes` (10); a single bigger or unknown-size tree goes alone. Sizes come from `du` (4 at a time, 20 s each, cached 12 h). Strictly one deletion at a time: each row is checked again right before its removal, the next starts only once the previous folder is gone plus 10 s per GB, and the run stops above a 1-min load of `max_load` (30), after `max_run_s` (300), or at the first failed removal. A removal that timed out but whose worktree Orca no longer lists counts as removed.
- **Idle workspaces (opt-in).** With `idle_long_auto_d` set (days, 3..365; unset or 0 = off), a removable `idle_long` row also goes automatically once it has been idle that many days and nothing of it can be lost: the remote branch it tracks has no commits HEAD lacks, no open hold names it, no ignored file looks like work, no process has its cwd in it, and `git ls-remote` confirms a branch on origin that contains HEAD. A check that cannot run blocks. Every check runs again right before the removal. The rest (and every `idle_long` row while this is off) is listed once a week in the `auto_cleanup` item with the `cleanup apply --include-idle --ids …` line for a go.
- **First run.** It only arms: it journals what would go and raises the report item. Actions start with the next hourly run.
- **Reporting.** Every action goes to the timeline (`cleanup`), and each run becomes one `auto_cleanup` item (P3) that rides along with the next wake. When the last run left more than 10 removable workspaces or 20 GB in its queue, one `cleanup_backlog` item (P3) with the count and size replaces the per-repo `cleanup_candidate` lines.
- **Off by default.** Turn it on in `policy.toml`:

  ```toml
  [auto_cleanup]
  enabled = true
  shell_idle_h = 3
  agent_idle_h = 2
  workspace_idle_h = 6
  # max_removes = 10       # workspaces per run (0..50)
  # max_remove_gb = 6      # GB deleted per run (0.1..100)
  # max_run_s = 300        # stop starting new removals after this (30..1800)
  # max_load = 30          # stop above this 1-min load (1..500)
  # stray_idle_d = 7       # an unregistered git worktree quiet this many days can be a stray_clean row (1..365)
  # idle_long_auto_d = 7   # also remove idle_long workspaces idle this many days with nothing to lose (3..365; unset = off)
  ```

  The installer writes `enabled = false` until the setup wizard asks.

## State archive (closed records out of state.json)

`state.json` is read by every command, so closed records that nothing live needs move out of it into append-only files beside it.

- **Closed decisions.** A decision closed (done, declined or obsolete, superseded too) at least 14 days ago moves to `decisions-archive.jsonl`, unless something live names it: `D<n>` or "decision N" in an open record's text, a task's or follow-up's `decision`, a decision link, or an `after-decision` gate.
- **Turn it on.** `hq.py archive run [--dry-run]` moves what is due now and arms the watcher's pass, which then runs every 6 hours. Nothing moves until that first run.
- **Roll back.** `hq.py archive restore --coll decisions --all` puts every archived decision back and disarms the pass; `--id D12,13` puts single ones back.
- **What reads it.** `show D<n>`, `decision list --all` (live and archived, in id order), dossier, re-proposal and grant checks, `--next decision:N`, `start --decision`, rule suggestions and the retro inputs. A `decision close` or `supersede` on an archived id restores it first; `keep` and `update` refuse it as closed. Scripts outside hq.py (the retro's `lost.py`, the Hindsight `rebuild.py`) read through `scripts/hq_records.py`.
- **Format.** One JSON record per line plus `archived_ms`; the last line of an id wins and `state.json` wins over the archive. A file that reaches 16 MB is renamed to a dated segment `decisions-archive-<first>-<last>.jsonl`; a reader skips a segment that ends before its window. Ids come from a counter, so an archived id is never handed out again.
