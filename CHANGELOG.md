# OpenHQ changelog

## 0.6.1

deja 0.26 removed `deja recap`, `deja wip` and other commands. With that version the session start of HQ and the Hindsight rebuild lost their part about past sessions.

- OpenHQ reads past sessions itself now, with `deja last` and `deja show`. `deja_sessions.py recap` prints what each session concluded.
- The daily monitor check `deja` names a deja command that OpenHQ needs and that is gone.
- When deja fails, `recall` says so in a `## WARNING` line. The old line was the first one cut when space was short.
- A Hindsight rebuild that had to skip deja no longer counts as complete for past sessions. The next good one reads the missed days too, up to 30.

Run `./install.sh --update`. If you edited `~/.claude/openhq/deja.md`, take the new command lines from the `.kit-new` file next to it.

## 0.6.0

Rules
- A base set of general rules in seven packs: core, communication, code, design, research, limits and ops. Each rule is one command with one reason.
- Switch packs and single rules for the whole HQ or for one project. `kind = "notes"` or `"personal"` leaves out the rules about code, tests and pull requests. See [the switches](skills/openhq/references/rules.md).
- Four safety rules (secrets, irreversible steps, money, sending in the owner's name) stay on and say so when a setting names them.
- `rules.own.toml` in the HQ home holds your own rules. An update never changes it.
- `hq.py rules --hq` and `hq.py rules --project <name>` show the rules in force and what decided each one.
- The setup asks what kind of project each one is and proposes the packs from its files.
- Gates follow the packs: without the code pack a task needs no `--deliver`, its brief asks for no tests or pull request, and the git guard refuses nothing there.

Ported from daily use
- Limit forecast: HQ measures how fast each login uses its five-hour limit. It warns once per window when the limit would be reached within two hours and before the reset, and `start` warns before it puts new work there. It needs the usage file of your status line. It moves no agent by itself.
- Server alarms: a small script that runs on your servers, checks other servers, sites and disks, and sends one message when something breaks and one when it works again. See [docs/server-alarms.md](docs/server-alarms.md).
- Review by the size of the change: `review_path` in policy.toml says how a repository's agent reviews before it merges.
- One question per decision: `decision open` points out several questions in one decision, or options without numbers.
- Readable names: `start` warns when a new workspace is named with a number or a placeholder.
- One simple shell command per call is a rule now, because Claude Code asks for permission when it cannot read a command.
- Root cause first: after two fixes that fail the same check, the agent tests the assumption both rest on.
- An agent's result line is stored whole. It was cut at 160 or 300 characters, often in the middle of the link to the evidence.

Fixed
- Session-start output stays under the 10,000 characters that Claude Code passes on. A busy HQ home could go over that limit, and then only a 2,000-character preview arrived. `hq.py recall --full` prints every row.
- `mirror` only marks workspaces that exist. A ready queue batch, a rule verdict or a full disk made it call Orca for a workspace that is not there.

### Upgrade from 0.5.0

Run `./install.sh --update`. Every pack is on until you switch one off, so your projects keep their rules and gates. What changes:

1. **The rule list moved.** `CLAUDE.md` in the HQ home no longer holds it; the rules come from the packs at each session start. If you never edited that file, the update replaces it. If you did, your file stays, the new one is next to it as `CLAUDE.md.kit-new`, and HQ reminds you that no switch reaches the old list. Take the new file or delete the `## Operating rules` section.
2. **A new hook.** An edited `.claude/settings.json` in the HQ home also stays, with a `.kit-new` next to it. Add its `hook-pack-rules` entry. Until then `recall` prints the rules, in a shorter form when space is short.
3. **Longer briefs.** The brief of each task now carries the rules of its project, about 4,000 characters for a code project. Switch packs off to shorten it.
4. **Rules that the engine carries out** are no longer in the text: aging queue rows, measuring a new rule after seven days, task costs, batching small rows, work after a login reset and the weekly knowledge check. They work as before.
5. To use the switches, set `kind` per project (`/openhq-setup` asks for it), or read `policy.toml.kit-new` for all keys.

## 0.5.0

- Install OpenHQ with the setup and retrospective skills, project settings and an isolated sandbox.
- Scope HQ and workers to one private domain per installation.
- Restore active owner rules and recent messages after compaction. Record prompt provenance and measure rule outcomes.
- Route each reported follow-up, mirror decisions and batch consented queue rows across login and executor pools.
- Review aging rows, pause dispatch, record task costs and inspect measured phase durations.
- Ship reusable brief review, root-cause and knowledge templates with the default rules.
