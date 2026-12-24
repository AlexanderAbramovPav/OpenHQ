---
name: openhq-setup
description: Set up or change OpenHQ after install.sh - checks prerequisites, asks the owner a few questions (autonomy, retro day, which projects and what kind each one is, GitHub, advisor, deja and Hindsight when installed, automations), shows the changes, and applies them only on yes. Also adds one project later. Use for /openhq-setup, "set up OpenHQ", "add a project to HQ", "change HQ's autonomy / retro day".
---

# OpenHQ setup

Engine: `python3 ~/.claude/skills/openhq-setup/scripts/setup.py` (below: `setup.py`). It edits only `policy.toml` in the HQ home, `~/.config/openhq/`, and, on a yes:
- to the advisor: `~/.claude/settings.json` (`advisorModel`) and one import line in `~/.claude/CLAUDE.md`;
- to an optional tool (deja, Hindsight, Firecrawl, context-mode, browser QA; each offered only when it is found): one import line each in `~/.claude/CLAUDE.md`;
- to keeping transcripts: `cleanupPeriodDays` in `~/.claude/settings.json`;
- to the git guard: one PreToolUse(Bash) entry in `~/.claude/settings.json`;
- to the task hooks: one SessionStart (`compact|resume`, `hq.py task-recall`) and one PreCompact (`hq.py hook-task-precompact`) entry in `~/.claude/settings.json`. These and the git guard are the kit's only global hooks.

Each of those is backed up first and reverted by `install.sh --uninstall`.

Without Claude, the same runs from a file: `setup.py apply --answers answers.toml` (example: `answers.example.toml` in the kit).

## Domain check

Before registration, check for `~/.config/openhq/domain`. In a pinned home give each project that exact `domain` in the answers. Refuse mixed domains. Keep projects, Orca and indexes in that private OS account.

## Steps

1. **Check.** `setup.py check`. If `ready` is false, tell the owner what is missing, with the fix from `need` (for example "run ./install.sh first", "start the Orca app"), and stop. `gh` is optional: say what it adds (GitHub inbox and sweep), and go on. A `warn` on `orca` or `claude` (older than the kit was checked with): pass it on, and go on. Note `deja`, `hindsight`, `firecrawl`, `context_mode` and `browser_qa` in the output (`ok` = found): they decide call 3. `stack` lists other tools found (report only; `docs/integrations.md` in the kit says what each adds).

2. **Start from the last answers.** If `~/.config/openhq/answers.toml` exists, read it and use those values as the recommended options below. A change of one thing ("set retro to Monday") needs only that question: edit the file, then go to step 5.

3. **Ask, in a few AskUserQuestion calls** (4 questions each at most; the recommended option first; "Other" is always there):
   - Call 1:
     - default autonomy: `approve` (recommended: HQ answers agents' questions and one-time local permissions; prompts, interrupts and new agents need you) / `full` (HQ also nudges and starts agents) / `brief` (report only);
     - retro day: Friday / Monday / Thursday;
     - retro time: 16:00 / 10:00 / 18:00.
   - Before call 2, list the projects Orca knows: `orca repo list --json` (names and paths). Call 2:
     - projects HQ should manage (`multiSelect: true`, up to 4 repos as options; more by name under "Other"; the HQ home itself is not a project);
     - GitHub: on (needs `gh` logged in: PR inbox, a daily read-only sweep of notifications and security alerts, idle-PR pings) / off;
     - advisor: no (recommended unless they use it) / yes, `opus`. Say what yes changes: `advisorModel` in `~/.claude/settings.json` plus the advisor rule imported from `~/.claude/CLAUDE.md`;
     - automations to keep on (`multiSelect: true`): morning brief, retro reminder, cleanup proposal, GitHub sweep. Auto-cleanup of idle terminals stays off unless they ask for it.
   - The kind of each chosen project, in a call of its own (one question per project, up to 4 per call). First run `setup.py propose --path <path> [--path <path> ...]`: it guesses the kind from the files and names the rule packs. Put the guess first as recommended and say what each kind means:
     - `code`: every pack (tests, pull requests, review, interface, research, limits, servers);
     - `research`: core, communication, research;
     - `design`: core, communication, design, research;
     - `notes` or `personal`: core and communication only. Agents there are not asked for tests, commits or a pull request.
     The safety rules (secrets, irreversible steps, money, sending in the owner's name) stay on for every kind. Single packs and rules: `references/rules.md` in the `openhq` skill.
   - Call 3, only when `check` found at least one optional tool. Two `multiSelect: true` questions, each listing only the tools found (skip a question with none). Every chosen tool imports `@~/.claude/openhq/<rule>` from `~/.claude/CLAUDE.md`:
     - history tools: deja (recommended: HQ's recall shows what recent sessions concluded, and agents search past sessions before they re-decide; `deja.md`) / Hindsight `hs` (only if they already run a Hindsight server and its rebuild; `hindsight.md`; say that `hs ask` makes LLM calls and that the index is only as fresh as its last rebuild);
     - work tools: browser QA (recommended: agents check UI changes in Orca's browser; `browser-qa.md`) / Firecrawl (fallback for web pages; a paid API with credits; `firecrawl.md`) / context-mode (large tool output stays out of the context; `context-mode.md`).
   - A tool not chosen is answered `false`. A tool not found is not asked about: say in one line where to get it (`docs/integrations.md` in the kit).
   - Call 4, up to three questions:
     - only when `transcripts.ok` is false: keep session transcripts: yes, 100 years (recommended: Claude Code deletes them after 30 days by default, and the retro and deja read them; `cleanupPeriodDays = 36500`) / no. Never offer 0: it turns transcripts off;
     - git guard: yes (recommended: a global hook that refuses a commit or push with conflict markers, or a commit that skips the pre-commit hooks; `ALLOW_NO_VERIFY=1` overrides) / no. Skip it when `git_guard.ok` is already true and they did not ask.
     - task hooks: yes (recommended: an agent HQ started gets its brief, HQ's later messages and the HQ-RESULT contract back after a compaction or resume; they print nothing in any other session) / no. Skip it when `task_recall.ok` is already true and they did not ask.

4. **Write the answers** to `~/.config/openhq/answers.toml` in the format of `answers.example.toml`:
   - `[owner]` language, retro_day, retro_time;
   - `[defaults]` autonomy;
   - one `[[projects]]` per repo, with `name` = Orca's repo name, `path`, `kind`, and `autonomy` (the default unless they said otherwise); `packs`, `rules_off` and `rules_on` only when they asked for them;
   - `[rules]` packs_off, off, on: only when they want a pack or a rule off everywhere;
   - `[github]` enabled;
   - `[advisor]` enable, model;
   - `[integrations]` deja, hindsight, firecrawl, context_mode, browser_qa: only the tools asked about in call 3 (a missing key keeps HQ's default: deja and Hindsight are used when their command is on PATH);
   - `[automations]` off = the schedules they turned off (names: `morning-brief`, `retro-reminder`, `cleanup`, `github-sweep`, `idle-prs`, `monitor`, `weekly-drift`, `pulse`), and `auto_cleanup`;
   - `[claude]` keep_transcripts_days = 36500 only on yes; `[hooks]` git_guard and task_recall = true or false when asked;
   - `[orca]` register_home = true, register_projects = true.

5. **Show, then apply on yes.**
   1. Run `setup.py apply --answers ~/.config/openhq/answers.toml --dry-run` and show its lines.
   2. When an advisor, `cleanupPeriodDays`, git-guard, task hook or `CLAUDE.md` import line is there, quote it on its own: it changes the owner's global Claude settings.
   3. Ask "Apply these changes?" (Apply / Change something / Cancel). Only on Apply, run the same command without `--dry-run`.
   4. Report the lines it printed, one per line. A `! rules:` line says that a switch had no effect, for example on a safety rule: pass it on.

6. **Finish.** Tell the owner, in their language:
   - HQ lives in the HQ home folder (`setup.py show` prints it). Open it in Orca and start Claude Code there: the first screen is HQ's briefing;
   - say "watch" to have HQ keep watching between turns;
   - the weekly retro reminder comes on the chosen day; `/openhq-retro` runs it any time;
   - `/openhq-setup` again changes any answer.

## Add one project later

"Add <repo> to HQ":
1. `setup.py add-project --path <repo path> [--name <Orca repo name>] [--kind code|research|design|notes|personal] [--autonomy approve|full|brief] [--merge-own] --dry-run`; get the kind from `setup.py propose --path <repo path>` and confirm it with the owner;
2. show the lines, ask, then run it without `--dry-run`.

It adds `[repo.<name>]` to `policy.toml`, adds the repo to the retro's `projects` domain, and runs `orca repo add` unless `--no-register`. `merge_own` lets that repo's own agent merge and ship its green PRs. Say so before you set it.

`references/projects.md` in the `openhq` skill explains the other per-repo keys (`continue`, `escalate`, `deploy_branch`, `brief`, `cleanup_keep`). Change those by editing `policy.toml`, not through the wizard.
