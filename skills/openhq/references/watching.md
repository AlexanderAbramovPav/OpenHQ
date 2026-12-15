# Watching: batching and cost

Read before changing `hq.py watch-mode` settings or when wakes look too frequent.

- **Where it is registered.** Only in the HQ home's own `.claude/settings.json` (`Stop` → `hq.py hook-stop`, `asyncRewake: true`). Never as a global hook in `~/.claude/settings.json`: a global Stop hook would start a watcher from every project session.
- **Batching.** P1 items wake at once. Other items wait and come together at most every `--batch-minutes` (default 15). Finished turns whose last line is not a question never wake on their own: they ride along with the next wake, or come as one `digest` wake every `--digest-minutes` (default 60). Above `--max-wakes-per-hour` (default 6) the batch window doubles (max 60 min). `--quiet 23:00-08:00` holds everything but P1 at night (off by default; `--quiet ''` turns it off). The wake's first line names its reason: `wake: p1 | batch | digest | result | deadline`.
- **Task results.** A task's verdict (`task_done`, `task_unmet`) wakes HQ on the poll that first sees it, past `--min-priority`, the quiet kinds and the batch window (quiet hours still hold it). The watchdog also flags a verdict no HQ turn has seen for 10 min and types one wake for it.
- **Short write output.** `task close`, `decision open/close`, `followup add/close` and `send` print one short line per object (`T12 done · next decision:5`, `decision 7 open`, `F9 open · due …`, `delivered yes · agent state now working`), then every warning or `say` in full as `  key: value` lines. `--json` prints the full JSON; a script that parses the output passes `--json`. Refusals, errors and a send that did not deliver print the full JSON either way.
- **A turn's writes in one call.** Every tool call is one more model request, and a wake's writes often come in a row.
  Collect them into one `hq.py batch`; write its file with a quoted heredoc in the same Bash call, Bash
  `timeout: 600000` (a few sends pass 120 s, and a kill loses the per-op summary):

  ```
  cat > <scratch>/ops.txt <<'EOF'
  followup close --id 12 --note "done in T5"
  task close --id T5 --outcome done --note "…"
  decision open < <scratch>/d.json
  send --terminal term_x --text "…" --enter --reason "…"
  ack --snapshot 17
  EOF
  python3 ~/.claude/skills/openhq/scripts/hq.py batch --file <scratch>/ops.txt
  ```

  - One op per line: the bare command's arguments, shell-quoted (a leading `hq.py` is dropped); `#` and blank lines
    are skipped. Multi-line text goes through the commands' own file options; a JSON stdin through a trailing
    `< PATH` (a bare `-` is refused). No shell runs: backticks and `$(…)` stay text; `|`, `>`, `;`, `&&` are refused;
    `$VAR` stays literal and `~` expands only in `< PATH`: write absolute paths. The pipe guard denies a live backtick or `$(` anywhere in a command
    that runs `batch` (an unquoted <<EOF).
  - Ops: `ack` (last), `note`, `mirror`, `send`, `followup add|close|snooze|link`, `decision open|close`,
    `task close|update`, `obligation close|link|snooze`, `hold set|clear`, `wait add|close`; at most 20. Outside a
    batch: `start`, `resume`, `auto-cleanup`, every read, and a write that needs an earlier op's output (a new
    decision id).
  - Every line passes argparse and the command's own argument checks before the first op runs; one bad line →
    `refused`, nothing ran. Each op then runs as its own `hq.py` process, in order: the bare command's gates,
    refusal and output.
  - Not atomic. The first non-zero op stops it; every op's state is printed: `applied`, `refused` (exit 2 or a JSON
    `refused`: nothing happened), `stopped` (any other exit: not delivered, a gate message, a crash or the 240 s op
    timeout; effect unknown, a send may have arrived) and `skipped`. The refused and skipped ops go to `<file>.rest`:
    fix the refused one there and run the batch on `.rest`. Never re-run an applied op (a note or a send would
    repeat) and never a `stopped` one blind: read its output first. Exit 0 = all applied, 2 = refused, 1 = stopped.
- **Reading records.** `hq.py show T12 F9 D7 H2 W1 [--fields a,b]` prints one line per task, follow-up, decision,
  hold or wait (a bare number is a decision); long strings are clipped unless named in `--fields`. Use it instead
  of `python3 -c` on state.json.
- **The pipe deny carries the fix.** When the pipe guard denies a write command with a hiding suffix (`| tail`,
  `2>/dev/null`, …), the deny ends with the same command minus that suffix, ready to run (with the timeout to give
  it when it is slow). Nothing else is changed; `ack`, heredocs and anything it cannot cut safely get the plain deny.
- **Report digests.** A result wake (`task_done`, `task_unmet`, `result_undelivered`, or a progress item carrying `result_line`) and `task close` show the task's report digest under the item, about 300 tokens: the report path, the first lines of its verdict section (Verdict, Summary, Status …, else its lead), its `NEXT:` lines numbered (`NEXT (replaces NEXT n): …` in the report replaces line n, marked) and the HQ-RESULT line (the task's recorded result first, else the report's).
- **Per-poll source trace.** Every poll that records its sources appends one actions.log row `{"action": "poll_sources", "by": watch|snapshot|thread|mirror, "pid", "ok": [sources], "failed": {source: error, token-shaped strings masked, clipped to 80}, "not_polled": [asked but skipped: a fresh cache, a TTL], "poll_failed"}`; a failed watcher poll (Orca down, or HQ's own poll raised) writes one too. Read: `grep '"poll_sources"' ~/.local/state/openhq/actions.log | tail`. recall «Last actions» and `hq.py log` skip these rows before their limit.
- **Cost.** The Stop hook logs each HQ turn's tokens as `turn` in actions.log. `hq.py stats --since 1d|7d` shows wakes per day, batch share, items per wake and tokens per turn.
- Outside the HQ home (no hook): `hq.py watch --interval <sec>` with Bash `run_in_background: true` works once; when it exits, run the cycle. Run from HQ's own session (the HQ home, not a task's terminal), it takes the same `watch.lock` slot as the Stop hook's watcher (line `<pid> watch`, emptied on a clean end), so it refuses to start beside a live parked watcher and no Stop parks a second one beside it; from any other session it watches without the slot, so HQ's wakes never go to that session.

## Schedules

The watcher also runs HQ's recurring jobs (`hq.py recall` lists them with last and next fire). Local time, 5-field cron (numbers, ranges, lists, `*`, `/step`). Each poll checks whether a slot passed since the last recorded one: it fires the latest slot once, only while it is under the schedule's `max_late_h`; an older missed slot is recorded as `skipped`. Three kinds:

- **plain:** a P1 `scheduled` item whose `why` is the prompt; HQ runs it inline.
- **headless:** `hq.py schedule-run` runs `claude -p` in the background with a narrow tool list and the sweep deny file; HQ wakes only when the run finds `ACT`/`ASK` lines (`schedule_result`), or when it fails (`scheduled`). Two identical failures pause it (`schedule_paused`).
- **local:** an in-process check, no LLM (idle PRs, weekly drift, pulse, retro reminder).

**Catch-up after the Mac was off.** A slot missed while the Mac slept or was off still fires on the first poll after it comes back, if it is within `max_late_h` (the retro reminder: 96 h, so a Friday slot still fires on Monday). The SessionStart recall prints `Retro due` too, so a due retro shows on the first screen of the next HQ session even without a watcher wake.

Starter set (policy `[schedules.<name>] enabled = false` turns one off, `cron = "…"` moves it; a headless one also takes `model = "…"`):

| Name | Default | Kind | What |
|---|---|---|---|
| `morning-brief` | `0 9 * * 1-5` | plain | the cycle plus the day's follow-ups |
| `retro-reminder` | `[owner] retro_day` + `retro_time` (Fri 16:00) | local | a P2 `retro_due` line with the hint, until `hq.py retro done` |
| `cleanup` | `30 17 * * 1-5` | plain | `hq.py cleanup plan` → one batched decision |
| `github-sweep` | `13 10 * * 1-5` | headless (GitHub adapter) | notifications and security alerts; `references/github-sweep.md` |
| `idle-prs` | `5 10 * * 1-5` | local (GitHub adapter) | the user's PRs waiting 2+ working days |
| `monitor` | `20 9 * * *` | local | the daily checks in `references/monitoring.md` (LaunchAgents, GitHub security and spend, expiry, usage) |
| `weekly-drift` | `40 9 * * 1` | local | banned patterns and memory facts to re-verify |
| `pulse` | `35 9-18 * * 1-5` | local, quiet | obligations no snapshot raised |

**Slot inbox.** Input that only matters when a scheduled slot fires (something for the morning brief, a note for the cleanup run) goes into `~/.local/state/openhq/slot-inbox/<schedule name>.md`, not into follow-ups that fire before the slot. When the slot fires, its prompt names the file and its line count; the turn uses the text and empties the file.

**Model by price, in steps.** Regular checks are deterministic code first (the `local` schedules, `hq.py monitor`), a cheaper model second (headless sweeps run `sonnet`; `[schedules.<name>] model` changes it), and the strong model only on what they found: HQ itself, and the agents it starts. Do not downgrade HQ or its agents to save cost.

## Urgent only

`hq.py watch-mode on --min-priority 1` wakes only for P1.

## Watchdog

The parked watcher lives inside the HQ session's Stop hook, so nothing inside the session notices when it dies, wedges, runs old code or loses a wake. Four guards cover that:

- **Re-exec on update.** The watcher sleeps in 5 s slices and compares hq.py's `mtime:size` stamp; when `install.sh --update` changes the file, it replaces itself (`execve`, same pid, same lock and deadline) instead of running old code until the next turn.
- **Lost wake, once.** A wake whose items were never `ack`ed 20 min later, while HQ is idle, puts those items back once (once per wake and once per key: a cycle that forgets to ack costs one repeat, not a loop).
- **Step record.** A parked watcher writes its current step to `watch.step` in the state dir (pid, step, since, polls). A step other than the sleep that runs 2+ min logs `watch` / `stuck_step` in actions.log (a wait on the state lock shows as `<step>:state.lock`; a local schedule step gets the schedule run's own 25 min). A SIGTERM or an exception out of the loop logs `watch` / `fatal` with the step, and the next watcher logs `watch` / `prev_no_poll` for a predecessor that never polled and never ended (a SIGKILL leaves no row of its own). A watcher that vanished without a row was most likely killed by the watchdog: read the `killed` field of the `watchdog` row first.
- **`hq.py watchdog`**, one tick run **outside** Claude every ~5 min. It reads `state.watch.watcher` (pid, code stamp, deadline, last poll) and reports: no live watcher while HQ is idle 20+ min, no poll for 10 min (counted from the later of the last poll and the watcher's own start: the last poll may be the previous watcher's; one that never polled since its start is named so and logged as `watch` / `no_first_poll`; a long local schedule is spared for 30 min; auto-cleanup runs detached), old code 2 min after an update, past its deadline, or a delivered wake that no HQ turn followed. It kills a wedged, stale or stray `hook-stop` and types one wake into HQ's terminal (at most one per 10 min; never mid-turn; nothing when HQ is closed). The tick reads state and its clock after its Orca calls and re-reads state right before the SIGTERM: a poll or a new watcher record in between spares the watcher (`kill_skipped`). A kill of a watcher parked by the last Stop is not refused as a turn in progress (transcript writes within 60 s of its record are that Stop's own). Exit 0 healthy, 1 a problem; `--dry-run` only reports. A watcher that stopped on purpose after quiet heartbeats is healthy, and no clock counts the time `watch-mode` was off. **Dead watcher, dead Stop hook.** The tick also reports, whatever the turn state says and without a kill: (a) the pid on `watch.lock` is dead and its watcher never ended, 20 min after its last sign (its record, its step, or for a hand watch the lock line's time); (b) `watch.step` of such a watcher is older than one poll interval + 10 min (a local schedule step: 25 min); (a) and (b) only while nobody polls; (c) HQ looks mid-turn over 120 min after the last Stop stamp, which means `hq.py hook-stop` dies before its first line (most often a hook `python3` older than 3.11). A tick whose only problems are these lines still runs the relay pass; the wake gates stay as they were, so with no HQ terminal the lines reach only `watchdog.log`, `actions.log` and the exit code. **Schedules with no watcher.** When no watcher has lived for 10 min (no live `hook-stop` or hand `watch`, no poll and no park; Orca may close an idle HQ chat, and its Stop-hook watcher goes with the process), the tick records the due schedule slots as a poll would and starts the headless runs, claimed under the state lock, so a later watcher never runs a slot twice (`slots` in its output, `watchdog_slots` in actions.log). A plain slot's `scheduled` item is in the next snapshot; an in-process local check waits for the next live watcher and still runs while its slot is under `max_late_h`. A healthy tick while HQ's turn is active and the watcher is gone (or silent for two intervals) also types queued relays (`send --queue`, auto-queued sends) into idle panes (`relay_pass` in its output; never under `--dry-run`).

Schedule it with launchd, cron or a systemd timer; it never messages anyone outside Orca. Nothing schedules it by default. Check it by hand first: `"$(cat ~/.config/openhq/python)" ~/.claude/skills/openhq/scripts/hq.py watchdog --dry-run`.

- **launchd (macOS).** The kit installs a LaunchAgent template but does not load it: `~/.claude/openhq/watchdog/openhq.watchdog.plist`, a tick every 5 min with your installer's Python and the `orca` folder on its PATH. The install and remove commands are in its header comment; the log is `~/.local/state/openhq/watchdog.log`.
- **cron or a systemd timer.** A scheduler does not get your shell's PATH: give it the directories of a Python 3.11+ `python3` and of `orca` (`command -v python3 orca`), or every tick fails or reports Orca down. A crontab line (adjust PATH to what `command -v` printed):

```
*/5 * * * * PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/usr/bin:/bin" python3 "$HOME/.claude/skills/openhq/scripts/hq.py" watchdog >> "$HOME/.local/state/openhq/watchdog.log" 2>&1
```

Never run it with a second HQ setup on the same machine (a kit checkout's tests or a sandbox): a non-dry tick kills every `hq.py hook-stop` it does not own. Try it first with `--dry-run`.

Rules for jobs that must survive a sleeping laptop are in `docs/scheduling.md`.
