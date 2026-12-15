# Scheduled jobs outside HQ

HQ's own schedules (the morning brief, the retro reminder, the sweep, the monitor) run inside the watcher and catch up on their own (`references/watching.md`, `max_late_h`). This page is for the jobs you run next to HQ with launchd: the backup (`docs/backup.md`), the Hindsight rebuild, your own scripts. A laptop sleeps, goes offline and runs on battery. A job should get through all of that without your attention.

## Rules for a job that survives a laptop

1. **Due means "the last success is older than the last slot".** Do not trust launchd to fire at the slot time. `StartCalendarInterval` runs a slot missed during sleep at the next wake, but a slot missed while the Mac was off never runs. A more robust shape: launchd starts the job every hour (`StartInterval 3600`, `RunAtLoad true`), and the job itself checks whether a slot has passed since its last success.
2. **Stamp the success only on exit 0.** Write `last_success` after the work finished cleanly, never before it starts. Any other exit leaves the stamp as it was, so the next run tries again.
3. **Exit 75 means "not now, try later".** Use it when the cause is outside the job: a disk that is not mounted, a server that is down, no network. It is not a failure and needs no alert.
4. **Skip quietly** when there is nothing to do or the conditions are wrong: not due yet, on battery (for heavy jobs), offline (for jobs that need the network), or another run still holds the lock. No log line for "not due", one line for the others.
5. **Back off after a failure.** Wait a few hours before the first retry, then retry at most once an hour. After about 5 failures in a row, stop until the next slot, so a broken job does not run all night.
6. **Take a lock with the process id in it.** A lock whose process is dead is stale: the next run takes it over.
7. **Set a hard timeout** and kill the whole process group when it expires. Count it as a failure.
8. **One dispatcher, many jobs.** macOS shows a "can run in the background" notification each time a LaunchAgent plist is added or changed. With one plist per job, every new or edited job shows one. Keep one dispatcher LaunchAgent that starts every hour and reads a registry (a JSON file of jobs with their slots and commands). A new job is then a registry entry, not a plist. Only a job that must run more often than hourly needs its own plist.

The kit's two plist templates (`openhq.backup`, `openhq.hindsight-rebuild`) follow rules 2 and 3 and run a missed slot at the next wake. They are separate plists because they are optional and off by default. If you run several jobs, put them behind one dispatcher instead.

## How a headless job logs in to Claude

A job that runs `claude -p` under launchd has no interactive session. It needs a login of its own:

1. Run `claude setup-token` once, in your own terminal. It prints a long-lived token for your Claude subscription.
2. Store it in your login Keychain. You type it into the prompt yourself; it never goes into the chat:
   `security add-generic-password -U -a "$USER" -s claude-code-oauth-token -w`
3. Read it in the job's wrapper script at run time and pass it only to that process:
   `CLAUDE_CODE_OAUTH_TOKEN="$(security find-generic-password -s claude-code-oauth-token -w)" claude -p ...`

Never put the token in a plist, a repo, a shell rc file or a backup: plists are plain text, and a backed-up or mirrored folder is copied elsewhere. Check that it works without printing it: run `claude -p "say ok"` with the variable set as above. The token expires after about a year. Write its expiry date in `runbooks.md`, so it does not run out by surprise.

Do not set `ANTHROPIC_API_KEY` for these jobs unless you mean to pay per token: an API key takes precedence over the subscription login. HQ's own headless runs remove it from their environment (README, "Safe defaults").
