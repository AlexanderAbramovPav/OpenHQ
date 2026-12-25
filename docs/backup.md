# Backup and restore

HQ's memory is plain files on your Mac. A lost disk loses everything HQ has learned: decisions, tasks, the timeline, your runbooks, each project's memory. The kit does not back anything up on its own. This page lists what to keep, gives an optional job that copies it, and the order to restore it in.

## What to back up

| Path | What is in it | Without it |
|---|---|---|
| `~/.local/state/openhq/` | `state.json` (decisions, tasks, follow-ups, holds), the timeline, retros, reports, briefs | HQ starts from zero |
| the HQ home (`~/openhq`, or what `~/.config/openhq/home` says) | `policy.toml`, `rules.own.toml`, `runbooks.md`, `CLAUDE.md`, `.claude/settings.json` | you answer the wizard again and lose your runbooks |
| `~/.config/openhq/` | the install manifest, the wizard answers, retro domains, the chosen Python | `--uninstall` can no longer revert the wizard's edits |
| `~/.claude/openhq/` | your copy of the project-lead brief, the deny lists | your brief edits |
| `~/.claude/projects/*/memory/` (and the same under your Orca profile, when `CLAUDE_CONFIG_DIR` is set) | each project's memory files | what agents learned per project |
| `~/.claude/CLAUDE.md`, `~/.claude/settings.json` | your global rules and settings | your own setup outside the kit |
| optional: `~/.claude/projects/*/*.jsonl` | session transcripts (large) | the retro and deja lose history older than the restore |

Never in a backup: API keys, tokens, logins. They stay in your Keychain (the `secret-entry` example in `runbooks.md`) and you enter them again on a new Mac.

## The optional job

`~/.claude/openhq/backup/hq-backup.sh` copies the paths above to a folder you choose (an external disk, an encrypted volume, a folder your cloud drive syncs) under the same relative paths. It skips `.env*` files, `.git` folders and the kit's own `.bak` copies.

```sh
sh ~/.claude/openhq/backup/hq-backup.sh /Volumes/Backup/openhq     # once, by hand
BACKUP_TRANSCRIPTS=1 sh ~/.claude/openhq/backup/hq-backup.sh ...     # with the transcripts
```

To run it every night, install `openhq.backup.plist` from the same folder; its header has the three commands, and the two that turn it off. It is off until you do.

**A git mirror.** When the destination folder is a git repo, the job scans the copy with `gitleaks dir` first and commits only when gitleaks finds nothing. Without gitleaks it does not commit. `BACKUP_PUSH=1` also pushes, to the remote you set. Use a private repo; the state holds your decisions and your colleagues' names.

Exit codes: 0 done, 75 the destination is not there now (an unmounted disk; the next slot tries again), 1 a real error. `docs/scheduling.md` has the rules every job like this should follow.

## Restore on a new Mac

1. Quit the HQ session, and boot out any kit jobs: `launchctl bootout gui/$(id -u)/openhq.<job>`.
2. Install Orca, Claude Code and git, clone the kit, and run `./install.sh`. This puts the skills and hooks back and creates a fresh HQ home.
3. Copy back, in this order:
   1. `~/.config/openhq/`. Then run `./install.sh` again: it rewrites the Python path for this Mac.
   2. `~/.local/state/openhq/`.
   3. the HQ home, over the fresh one (keep its `.git`).
   4. `~/.claude/openhq/project-lead.md`, the memory folders, and your `CLAUDE.md` and `settings.json` if you backed them up.
4. Run `/openhq-setup` once (or `setup.py apply --answers ~/.config/openhq/answers.toml`). It applies your answers again: the advisor, the rules, transcript retention, the git guard, the Orca repos.
5. Log in again: `claude`, `gh auth login`, and every tool `runbooks.md` names. Enter the keys again from their source (`secret-entry`).
6. Install the jobs you had again (their plist headers).
7. Start HQ in the home. The first screen is the briefing: check that the decisions and tasks you expect are there (`hq.py recall`).
