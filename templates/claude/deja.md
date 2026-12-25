# deja: past sessions, verbatim (installed by the OpenHQ)

`deja` indexes the transcripts of your past agent sessions (Claude Code, Codex, Cursor and others) on this machine. It runs no LLM and costs nothing per call. It holds **what happened**: what was tried, what an agent said, which command ran. It does not hold rules (those are memory files) or current state (that is `hq.py`).

## When to call it

- **Before you say "we never did X" or "X does not exist here".** Search first.
- **Before you debug an error or rebuild something that may already exist.** `deja fix` and `deja how` show what ran last time.
- **When the user says the work happened before** ("didn't we fix this?", "like last time").
- **For a retro or a period** ("what did we do last week"): the `recap` command below, then open the sessions it cites.

```bash
deja "<keywords>"                  # ranked past sessions with snippets
deja --since 30d "<keywords>"      # only the last 30 days
deja show <session-id>             # read one session, message by message
deja handoff <session-id>          # a brief to continue a dead or compacted session
deja handoff                       # the same for this project's last session: what it was doing
python3 ~/.claude/skills/openhq/scripts/deja_sessions.py recap --since 7d   # what each session concluded, by project
```

## How to read what it returns

- **Search with the words the session used.** Keyword search misses paraphrases and other languages: add English keywords next to the user's own words, and try a second wording before you conclude "not found".
- **A snippet is a pointer.** Open the session (`deja show`) before you quote it or act on it.
- **A session's claims are not facts.** `handoff` and `recap` repeat what an agent said. Check the file, the PR or the command output before you rely on it.
- **A rule or a rejected option it surfaces outranks your default.** Follow it, and say so in one line.
