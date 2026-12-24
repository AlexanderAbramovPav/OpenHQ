# OpenHQ

**See which coding agents need you without checking every tab in Orca.**

[Русская версия](README.ru.md) · [Quick start](#quick-start) · [Set up with an agent](docs/for-your-agent.md)

One agent needs permission to run tests. Another is stuck on a question, and a third finished twenty minutes ago. You keep switching tabs to check on them and still miss things.

With OpenHQ, one Claude Code session (HQ) watches your Orca workspaces. It answers routine questions using your instructions and only asks you when it needs a decision.

```mermaid
flowchart TD
    You[You] -->|Set priorities| HQ[HQ session]
    HQ -->|Ask when needed| You
    HQ -->|Watch and act| API[API agent in Orca]
    HQ -->|Watch and act| Web[Web agent in Orca]
    HQ -.-> Review[Weekly review]
    Review -.->|Rules you choose| HQ
```

## What you get

- **One list of questions.** *Waiting for you* puts urgent questions first. You see finished work separately. A task stays open until HQ reports its result and closes it.
- **Control per repository.** Let HQ approve a local test run in one project and just report what happens in another.
- **Fewer tiny pull requests.** HQ can group related fixes in the queue into one task and one pull request. Large features stay separate.
- **Plan around usage limits.** Give the planner usage data for each login. It checks both five-hour and weekly limits before suggesting where to run a task.
- **Rules that fit the project.** Agents start with a base set of rules. Switch packs or single rules off where they do not fit, such as tests and pull requests for your notes.
- **Less repetition.** Save a correction as a project rule. HQ restores active rules when Claude shortens a long conversation.
- **A weekly review.** HQ finds recurring problems in session history. You pick the fixes, and HQ checks a week later whether they worked.
- **Separate work and personal knowledge.** Run a private installation for each, with its own repositories, history, and search indexes.

## Quick start

[Try the offline example](#test-without-live-sessions) or connect your workspaces below.

You’ll need macOS, Git, Python 3.11+, Claude Code, and a running Orca app with `orca` on your PATH.

**Need to keep work and personal data apart?** Follow the [private setup guide](docs/domains.md) first. Use a separate OS account or virtual machine for each. By default HQ can see every workspace in the running Orca instance.

Clone this repo into `~/Dev/OpenHQ`. Leave `~/openhq` free for the HQ session. Run one line at a time. Check the planned changes before installing. Run the last line in Orca to start Claude Code in the HQ home.

```sh
cd ~/Dev/OpenHQ
./install.sh --dry-run
./install.sh
cd ~/openhq && claude
```

1. In Claude Code, type `/openhq-setup`. Pick one project, a weekly review time, and `brief` to start in report-only mode.
2. Review and apply the settings. Type `/openhq` to see your first briefing.
3. Ask “Which agents are waiting for me?” and compare the answer with a workspace you know.

## Get the most out of it (5 min)

### Start the morning with the briefing

Read *Waiting for you* first. Handle urgent items and anything blocking work. Scan *Done* for results and *Waiting on others* for reviews and checks. If the list says `unchanged`, the same items are still open. Ask “Show me the full list” to see them again.

### Answer by number

Each numbered item is a choice (`decide`) or a step only you can take (`do`). Replace `N` with the number beside the item. You can answer several at once, one per line.

| Reply | Meaning |
| --- | --- |
| `N - 1` | Pick the first option when HQ offers a choice. |
| `go N` / `skip N` | Accept or decline the proposed action. |
| `N done` | Tell HQ you finished your step, such as signing in. |

Read the proposed action before saying yes. Your answer stays marked as in progress until HQ closes the item.

### Delegate one project at a time

Run `/openhq-setup` again or set `autonomy` under the project’s `[repo.<name>]` section in `~/openhq/policy.toml`.

| Mode | What HQ can do on its own |
| --- | --- |
| `brief` | Report what happened and ask before acting. |
| `approve` (default) | Answer routine questions and grant one-time local permissions in sessions HQ started. |
| `full` | Also start agents and redirect stuck ones. Permission checks still apply to pushes, merges, and deployments. |

Try asking HQ for a result you can check.

> Ask the API agent to reproduce the failing test, fix it, and show me the passing test. Keep the change local.

### Teach HQ what to do next time

> For the API repo, always run the integration tests before reporting a fix. Save that as a rule for this project.

If that changes an earlier rule, ask HQ to replace it. Run `/openhq-retro` at the end of the week to review repeated mistakes and choose what to change.

### Choose the rules for each project

OpenHQ comes with short rules in seven packs: `core`, `communication`, `code`, `design`, `research`, `limits`, and `ops`. The setup asks what kind of project each one is and picks the packs. A folder of notes gets `core` and `communication`, so nobody asks for tests or a pull request there.

```toml
# ~/openhq/policy.toml
[rules]
packs_off = ["ops"]            # off everywhere

[repo.journal]
kind = "notes"                 # code, research, design, notes or personal
rules_off = ["full-paths"]     # one rule off in this project
```

`./openhq rules --project journal` shows each rule and where it comes from. Put your own rules into `~/openhq/rules.own.toml`; updates leave that file alone. Four safety rules (secrets, irreversible steps, money, and sending in your name) stay on. [All switches](skills/openhq/references/rules.md)

### Know when to pause

Say “stop watching” to turn off monitoring and “watch” to turn it back on. To stop new tasks while you review work, use `pause` below. An active agent may finish its current turn before it gets the stop request.

Keep secrets out of prompts and saved rules. HQ stores your messages in full locally and restores the last ten after a long conversation is shortened. Model providers and connected services receive the content you send them.

## Details

### Installation and defaults

Setup warns if you’re running a version older than Orca 1.4.251 or Claude Code 2.1.312. The engine uses the Python standard library. GitHub support needs a signed-in `gh`. GitHub, posting reviews, and automatic cleanup are off by default.

The installer adds three Claude Code skills, hooks, and an HQ home at `~/openhq`. Use `--home DIR` to choose a new or empty folder under your home, outside the clone. State and reports live in `~/.local/state/openhq`. The wizard asks before changing global Claude settings for integrations or task hooks. See [installed files, permissions, and settings](docs/settings.md).

To set up without Claude, copy the [sample answers](answers.example.toml) from the clone and edit the copy before running the preview. Remove `--dry-run` to apply it.

```sh
py=$(cat ~/.config/openhq/python)
cp answers.example.toml ~/hq-answers.toml
# Edit ~/hq-answers.toml before continuing.
"$py" ~/.claude/skills/openhq-setup/scripts/setup.py apply --answers ~/hq-answers.toml --dry-run
```

### Daily commands

Run these from the HQ home as needed.

```sh
./openhq asks --changed --tasks
./openhq queue list
./openhq pause --reason "Review in progress"
./openhq resume
```

Pause blocks new starts, queued work, and HQ schedules. Add `--until "YYYY-MM-DD HH:MM"` to the pause command to resume at a local time. Independent background jobs keep running.

For multiple logins, set up each login on the host and configure routing and usage files. OpenHQ leaves credentials unchanged. The [command reference](docs/settings.md#installed-commands) also covers queue review dates, cost estimates, and how to check whether a rule helped.

### Update or uninstall

From the clone, preview changes with `./install.sh --update --dry-run`, then run `./install.sh --update`. The installer preserves your home files. Compare any new `.kit-new` templates with yours before restarting. Coming from 0.5.0, read the [upgrade note](CHANGELOG.md#upgrade-from-050). Installations under an older product name stay separate.

Run `./install.sh --uninstall` to keep edited files and local state. Adding `--purge-state` deletes HQ’s state. [Back up first](docs/backup.md).

### Test without live sessions

In the clone, try the offline planner with Python 3.11+. The planner suggests grouping two fixes into one 45-minute task on the second login.

```sh
python3 skills/openhq/scripts/plan_queue.py < templates/queue.example.toml
```

Run `sh tests/sandbox.sh` for the full check. It uses a temporary home, fake workspaces, and stub tools to test installation, setup, all three test suites, a dry run, isolation, reinstall, uninstall, and update. Look for `SANDBOX PASSED`.

### Further reading

- [Rule packs](skills/openhq/references/rules.md) · [Policy template](templates/home/policy.toml) · [Memory](docs/memory.md)
- [Scheduling](docs/scheduling.md) · [Server alarms](docs/server-alarms.md) · [Backups](docs/backup.md) · [Optional integrations](docs/integrations.md)
- [Architecture](docs/architecture.md) · [Adapters](docs/adapters.md) · [Porting to another host](docs/architecture.md#porting-to-another-host) · [Changelog](CHANGELOG.md)
