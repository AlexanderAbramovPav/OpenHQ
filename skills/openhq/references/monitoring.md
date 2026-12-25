# Monitoring (self-checks)

`hq.py monitor [--dry] [--check C]… [--json]` runs HQ's own checks in-process (no LLM). The `monitor` schedule (daily 09:20) runs the daily checks below; the `weekly-drift` schedule (Mon 09:40) runs `banned_patterns` and `memory_verify`; its result is a `schedule_result` with `INSIGHT [check]` lines that never wake (P3), or `ACT [check]` lines (P1) for a real problem.

| Check | What |
|---|---|
| `launchd` | a LaunchAgent of yours (label prefixes `[monitor] owner_prefixes`) that is neither loaded nor disabled, so it never runs: ACT with the load command |
| `advisor_setting` (`[advisor] enabled`, `never_as_worker` not false) | the login's `settings.json` has no `advisorModel`, cannot be read, or (when policy `[models] advisor` pins an id) holds another id or an alias: new sessions start without the advisor, or on whatever the alias resolves to. ACT once; set that key only |
| `keepalive` | a KeepAlive service of yours (a database, a model server) that is not loaded or has no process: ACT with the restart command |
| `job_logs` | `WARN`, `ERROR` or `skipped` in the last lines of such a job's stdout/stderr log from the last 48 h: INSIGHT |
| `dependabot` (GitHub adapter) | your repos (and `[monitor] github_org`'s) pushed in the last 90 days without Dependabot alerts: INSIGHT asking you to enable them (HQ never does); open critical/high alerts counted |
| `actions_spend` (GitHub adapter + `[monitor] github_org`) | this month's GitHub Actions spend of the org against its Actions budget (or `[monitor] actions_cap_usd`, default $10): ACT once at 80 % and at 100 %; a budget that does not stop usage is flagged once |
| `ghas` (GitHub adapter + `[monitor] github_org`) | GitHub Advanced Security turned on for the org's new repos or for a private repo: ACT once (it is billed per committer, with no budget stop) |
| `expiry` (`[monitor] hosts`, `domains`) | a TLS certificate under 14 days, or a domain registration under 30 days: ACT once per expiry date; a renewal is an INSIGHT |
| `usage` (`[monitor] usage_file`) | the weekly Claude limit % from a JSON file your status line writes (for example claude-hud's external usage file). A fact, never a gate: see the usage row in `routing.md` |
| login forecast (`[monitor] usage_file`, `login_files`; runs with every poll, not with the daily checks) | a login whose five-hour limit is full within 2 hours and before its reset, at the pace of the last half hour: the `login_wall` item, once per window. `hq.py start` warns when the login would stand at 90 % or more at its reset. Needs `five_hour.used_percentage` and `resets_at` in the file; with fewer than two readings 10 minutes apart it says nothing |
| `deja` (when deja is used) | a deja update removed or changed a command that OpenHQ runs or tells agents to run: INSIGHT with the command. By hand: `python3 ~/.claude/skills/openhq/scripts/deja_sessions.py check` |
| `banned_patterns` | patterns the user banned (in hq.py `BANNED_PATTERNS`, plus the phrases of superseded rules) that drifted back into SKILL.md, references, the HQ memory dir, `~/.claude/*.md` or the HQ home policy; `references/self-learning.md` |
| `memory_verify` | memory facts that name a file, a command or a LaunchAgent label that no longer exists, or have no `verified:` for 30 days |
| `rule_retro` | Legacy rules without measurement dates go into the retro inputs. |

- **Off switch:** policy `[monitor] off = ["memory_verify"]`, or `hq.py monitor --off <check> [--days N]`; `--on <check>` turns it back on.
- **LaunchAgent prefixes** that count as the user's own: policy `[monitor] owner_prefixes` (default `openhq.`, `dev.`, `homebrew.mxcl.`, `sh.brew.`; a list replaces it).
- **A check without its config is silent:** no LaunchAgents with those prefixes, no `github_org`, no `hosts` / `domains`, no `usage_file` → no line. The network checks are skipped while the Mac is offline.
- `hq.py recall` repeats the last digest under `## Monitoring`.
- Each `ACT` line that is a two-way door on this Mac (reload a LaunchAgent): fix it and report under Done; anything outward or billed is a decision. Never edit memory files yourself: list them for the user.
