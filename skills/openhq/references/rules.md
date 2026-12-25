# Rule packs and switches

OpenHQ ships a set of general rules for running agents. Each rule is one command with one reason. They sit in packs, and every pack and every rule has a switch, for the whole HQ or for one project.

| Pack | What it is about |
| --- | --- |
| `core` | Honest reports, root cause first, dates from evidence, and the safety rules |
| `communication` | How to answer the owner and how to ask for a decision |
| `code` | Tests, pull requests, review, merge and CI |
| `design` | Interface work |
| `research` | Sources and checked numbers |
| `limits` | Logins, usage limits, starting and following up agents |
| `ops` | Servers, backups and production |

The rules are in `rules.toml` of the `openhq` skill. An update replaces that file, so do not edit it.

## See what applies

```sh
hq.py rules --hq                  # the HQ session
hq.py rules --project journal     # the agents of one project
hq.py rules --project journal --json
```

Each line shows the rule's id, its pack, the file it comes from (`kit` or `rules.own.toml`) and the setting that decided it.

## Switch by the kind of project

```toml
[repo.journal]
kind = "notes"
```

| `kind` | Packs |
| --- | --- |
| `code` | all |
| `research` | core, communication, research |
| `design` | core, communication, design, research |
| `notes`, `personal` | core, communication |

A project without `kind` and `packs` gets the packs of the HQ, which is every pack by default.

## All switches

In `policy.toml`:

```toml
[rules]                          # the whole HQ
packs_off = ["ops"]
off = ["measured-estimates"]     # single rules off
on = ["way-back"]                # single rules on although their pack is off

[default]                        # every project without its own value: the same keys as below
kind = "code"

[repo.web-app]                   # one project
packs = ["core", "code"]         # instead of kind; packs = [] leaves the safety rules only
rules_off = ["fresh-eyes"]
rules_on = ["sources"]
```

The first line that speaks wins:

1. A safety rule is always on.
2. `rules_off` and `rules_on` of the project, then those of `[default]`.
3. `[rules] off`.
4. `packs` of the project. It may name a pack that the HQ has off.
5. `kind` of the project, without the packs in `[rules] packs_off`.
6. For a project with neither: `[rules] on`, then `[rules] packs_off`.

## Safety rules stay on

`secrets`, `irreversible`, `money` and `owner-name` have no off switch. When a setting names one, or switches the core pack off, HQ keeps the rule and says so at the session start, in `hq.py rules` and in the setup wizard.

## Your own rules

Write them into `rules.own.toml` in the HQ home. The file explains its fields. An update never changes it. Your rules show up as `own.<id>` and follow the same switches. A rule that HQ records from a chat (`hq.py note --rule`) is a separate list: `hq.py rules --active`.

## What a switch changes

- **HQ session.** A SessionStart hook (`hq.py hook-pack-rules`) prints the rules in force. A rule that is off is not in that text.
- **Agents.** The brief of a task lists the rules of its project and leaves the others out. The built-in sentences of the brief follow the same switches: root cause, waiting, helpers, knowledge, tests of the interface.
- **Gates.** With the code pack off, `hq.py start --shape ship` needs no `--deliver`, and the brief asks for changed files, not for tests, a commit or a pull request. The optional git guard refuses nothing there. An explicit `--deliver pr` still wins, and HQ says so.

Not covered: the tool rules that the wizard imports into `~/.claude/CLAUDE.md` (`[integrations]`). Claude Code loads that file in every session on the computer, so a project cannot switch them off.
