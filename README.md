# OpenHQ

[Russian](README.ru.md) · [Set up with an agent](docs/for-your-agent.md) · [Architecture](docs/architecture.md) · [Changelog](CHANGELOG.md)

OpenHQ is one Claude Code session that coordinates work across Orca workspaces. It watches for stuck agents, failed checks and finished tasks. It handles routine steps within the authority you give it and keeps choices that need you in one list.

```text
Waiting for you (1)
12 · decide · Release the guide? → go 12 publishes the reviewed draft

Done
T8 · Fixed the broken example. The local test passes.
```

You can answer “go 12” or “skip 12”. HQ records the answer. A later briefing shows only an unchanged line if the list is the same. A finished task stays pending until HQ names the result and closes it.

## Start in five minutes

For the packaged integration, use macOS, Git, Python 3.11+, a running Orca app with its CLI on PATH and Claude Code. The setup check warns below Orca 1.4.251 or Claude Code 2.1.312. The engine uses the Python standard library. GitHub support is optional and needs an authenticated `gh`.

**Need to keep work and personal data apart?** Start with [private domains](docs/domains.md) before opening HQ. Use a separate OS account or VM for each. The default installation can see all workspaces in its Orca instance.

1. Clone this repository under a projects directory such as `~/Dev/OpenHQ`. Keep `~/openhq` free for the installed home. In the clone, preview the install and run it.

   ```sh
   ./install.sh --dry-run
   ./install.sh
   ```

2. Open the HQ home in Orca and start Claude Code there.

   ```sh
   cd ~/openhq && claude
   ```

3. Type `/openhq-setup`. Choose a weekly review time and one project. For a first tour choose `brief` to see activity without delegating actions. Review the proposed changes before applying them.
4. Type `/openhq`. Compare the first briefing with a workspace you know. Ask “Which tasks are waiting on me?” or “Show me what changed in repo-a.” Say “stop watching” to turn off background monitoring.

**Giving this repo to your agent?** Ask it to follow [docs/for-your-agent.md](docs/for-your-agent.md). On a different host, start with the [adapter exercise](docs/architecture.md#porting-to-another-host). The packaged launcher expects Orca.

## Try it without live sessions

Run `sh tests/sandbox.sh` from the clone. It uses a temporary HOME, synthetic workspaces and stub tools to exercise installation, the wizard, all three test suites, a dry run, domain refusals, reinstall, uninstall and update. Look for `SANDBOX PASSED`.

To see how two small tasks fit into one PR and one capacity budget, run the offline example.

```sh
python3 skills/openhq/scripts/plan_queue.py < templates/queue.example.toml
```

## What you control

| Setting | Effect |
|---|---|
| `brief` | Report only. Ask before acting. |
| `approve` (default) | Answer routine questions and grant narrow, one-time local approvals in HQ-started workspaces. |
| `full` | Also allow proactive starts and redirects within policy. Sensitive and outbound actions still have checks. |

The default HQ home is `~/openhq`. Its `policy.toml` holds per-project settings. `--home DIR` selects a new or empty folder under your home. The wizard can also run from [an answers file](answers.example.toml). The installer keeps your files and offers changed templates as `.kit-new` files.

```sh
py=$(cat ~/.config/openhq/python)
cp answers.example.toml ~/hq-answers.toml  # edit outside the clone
"$py" ~/.claude/skills/openhq-setup/scripts/setup.py apply --answers ~/hq-answers.toml --dry-run
```

Remove `--dry-run` to apply the reviewed settings. The wizard can change global Claude settings when you enable integrations or task hooks. GitHub, automatic cleanup and posting reviews ship off. State and reports live under `~/.local/state/openhq`. Model providers and enabled services receive the content you send them.

## Daily use

Run the installed command from the HQ home.

```sh
./openhq asks --changed --tasks
./openhq queue list
./openhq pause --reason "Review in progress"
./openhq resume
```

Pause blocks dispatch and new starts. Active workers get a stop request through their next safe relay. It can take until the current turn finishes. Add `--until "YYYY-MM-DD HH:MM"` in local time for automatic resume.

Read the [operating rules](templates/home/CLAUDE.md) and [command settings](docs/settings.md) for queue aging, cost estimates and rule verdicts. The planner selects a login and executor for HQ. Configure the login contexts on your host. OpenHQ leaves credentials unchanged.

The prompt hook stores full owner messages locally and restores the last ten after compaction. Keep secrets out of prompts. Use [memory](docs/memory.md), [scheduling](docs/scheduling.md) and [backup](docs/backup.md) to manage local data. Run `/openhq-retro` for the weekly review. [Integrations](docs/integrations.md) are optional.

## Update or uninstall

From the clone, run `./install.sh --update --dry-run` to preview an upgrade, then `./install.sh --update`. Compare any `.kit-new` files before restarting. OpenHQ uses its own paths. An installation under a previous product name stays separate.

`./install.sh --uninstall` preserves edited files and local state. Adding `--purge-state` deletes HQ's state. [Back up](docs/backup.md) first.
