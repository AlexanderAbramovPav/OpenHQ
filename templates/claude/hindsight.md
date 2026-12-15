# Hindsight (`hs`): a derived index over your memory (installed by the OpenHQ)

`hs` queries a local Hindsight server. Hindsight holds an index that a rebuild job makes from four sources: memory files, HQ's decisions and holds, HQ's timeline notes, and deja session recaps. It answers questions that cross sessions: "why is X paused", "what did we decide about Y", "what changed in Z".

**It is never a source of truth.** Nobody writes to it by hand. A fact that matters goes into its source (a memory file, `hq.py note`, a hold); the next rebuild picks it up.

## When to call it

- **Before you re-decide anything that has history,** and before you answer "how did we fix X", "what did we decide about Y", "why is Z paused" or "what changed in W". Use it together with deja and `hq.py dossier`, not instead of them.
- **`hs find` first.** It recalls facts with their sources and makes no LLM call.
- **`hs ask` only for "why" and "what changed".** It writes an answer with sources, and it costs several LLM calls and a large prompt each time.

```bash
hs find "<question>"     # facts, each with the document it came from
hs ask "<why / what changed>"   # a written answer with sources (LLM calls: use sparingly)
hs status                # is the server up, and how old is the index
```

## How to read what it returns

- **Open the cited source before you act on an answer or repeat it.** The `doc:` / `sources:` line names it: a memory file path, `decision:<n>`, `hold:H<n>`, `timeline:<id>` or `deja:<harness>:<session>` (read that one with `deja show`). If the source and Hindsight disagree, the source wins.
- **Check the freshness line.** Every answer prints `index rebuilt N h ago`; past 48 h it warns. Anything newer than the last rebuild is only in the sources: check deja, `hq.py recall` and the memory files.
- **"Server not running"** is not "no answer": start it (`hs status` says how), or fall back to deja and the memory files.
