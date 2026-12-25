# Optional integrations

HQ works without any of these. Each one is used only when it is installed, and HQ behaves the same when it is missing.

## Advisor model

The Claude Code advisor is a second, stronger model that you consult at decision points.

- **Turn it on.** Answer yes in `/openhq-setup`, or set `[advisor] enable = true` in the answers file. The wizard then:
  - sets `advisorModel` in `~/.claude/settings.json`;
  - adds `@~/.claude/openhq/advisor.md` to `~/.claude/CLAUDE.md`, which loads the rule for when to call the advisor;
  - sets `[advisor] enabled = true` in `policy.toml`.
- **Turn it off.** `install.sh --uninstall` reverts those edits. To turn it off by hand, remove the import line and the key, and set `[advisor] enabled = false` in `policy.toml` (else the monitor's `advisor_setting` check warns about the missing key).
- **Keeping agents off it.** With `[advisor] enabled` and `never_as_worker` not false (the default), HQ: refuses `hq.py start --model <the advisor model>` without the user's words (`--owner-quote`); refuses a start that types no `--model` while the login's default `model` (or a `model` pin in the HQ home's `.claude/settings.local.json`) is the advisor model, and prints a one-line fix; flags a task whose status line shows the advisor's family (`model_mismatch`); and warns from the daily monitor when `advisorModel` is missing (check `advisor_setting`). Set policy `[models] agent` so every start types `--model` and the login's default never decides; `[models] advisor` pins the id the monitor expects. `hq.py send` and the HQ Bash guard never type `/model` into a pane except the agent model, because `/model` rewrites the login's default for every later agent.
- **What the rule says.** Call the advisor after orientation and before the first edit. Call it again for architecture, security, data, deploys or money, and before you call non-trivial work done. It is in `templates/claude/advisor.md`, so edit it to taste.

## deja: past sessions, verbatim

[deja-vu](https://github.com/vshulcz/deja-vu) (command `deja`, MIT license) indexes the transcripts of your past agent sessions on this machine: Claude Code, Codex, Cursor and many other agents. It is one local binary. It runs no LLM, and indexing and search stay on your machine, so a search costs nothing. It holds **what happened**: what was tried, what an agent said, which command ran.

**What HQ gets from it**

- `hq.py recall` (the start of every HQ session) adds a block "what HQ sessions concluded (2 days)" (`deja_sessions.py` reads them with `deja last` and `deja show`). It may take 5 s, and the block is capped at about 600 tokens. When deja is slow or fails, recall says so in one `## WARNING` line.
- The daily monitor check `deja` tells you when a deja update removed a command that OpenHQ uses.
- Agent briefs that HQ writes end with "before you re-decide anything that has history, check `deja "<keywords>"`".
- The weekly retro can use it to find moments faster. It still opens the transcript that deja cites.
- With the rule turned on (see below), every session knows when to search: before it says "we never did X", before it debugs a known error, and when you say the work happened before.

**Install and check**

```bash
brew install deja-vu          # Homebrew formula "deja-vu". `brew install deja` is a different tool
deja install --auto           # builds the first index and wires recall hooks and MCP into your agents
deja --version
deja doctor                   # self-check of the index and the wiring
python3 ~/.claude/skills/openhq/scripts/deja_sessions.py check   # does this version have what OpenHQ uses?
```

The project README lists other ways to install it (an install script, `go install`, npm, Scoop and winget, a Claude Code plugin). Sources checked on 2026-11-07. OpenHQ is tested with deja 0.26.3.

**Cost.** No LLM calls. The index lives in a local cache. deja uses the network only for its own update and version checks (`DEJA_OFFLINE=1` turns them off) and for optional semantic search (`deja embed`), which needs an embedding endpoint that you configure. HQ does not use semantic search.

## Hindsight: a derived index for "why" and "what changed"

[Hindsight](https://github.com/vectorize-io/hindsight) (MIT license, Python package `hindsight-api`) is an agent memory server. You give it documents. It extracts facts, links them over time, and answers questions with the documents behind each fact. For HQ it answers questions that cross sessions: "why is X paused", "what did we decide about Y", "what changed in Z".

**It is never a source of truth.** The index is rebuilt from four sources: memory files, HQ's decisions and holds, HQ's timeline notes, and deja recaps. Nobody writes to it by hand. A fact that matters goes into its source (a memory file, `hq.py note`, a hold), and the next rebuild picks it up. Open the cited source before you act on an answer. When the two disagree, the source wins.

**What HQ gets from it**

- Agent briefs that HQ writes add `hs find "<question>"` to the "check history" line.
- The retro may use `hs find` as a pointer, then opens what it cites.
- With the rule turned on, every session runs `hs find` before it re-decides something that has history. It also checks the freshness line (`index rebuilt N h ago`, with a warning past 48 h).

**Install and check.** Start the server (from the upstream README), then put the kit's `hs` on PATH:

```bash
# Docker: API on :8888, web UI on :9999. Pick an LLM provider with HINDSIGHT_API_LLM_PROVIDER: hosted
# (openai, anthropic, ...), local (ollama, lmstudio), or an existing subscription (claude-code, openai-codex)
docker run -d --name hindsight --restart unless-stopped -p 8888:8888 -p 9999:9999 \
  -e HINDSIGHT_API_LLM_PROVIDER=... -e HINDSIGHT_API_LLM_API_KEY=... \
  -v hindsight-data:/home/hindsight/.pg0 ghcr.io/vectorize-io/hindsight:latest
# or without Docker: pip install hindsight-api && hindsight-api

ln -s ~/.claude/openhq/hindsight/hs ~/.local/bin/hs     # the kit's thin client (upstream has no `hs`)
cp ~/.claude/openhq/hindsight/hindsight.example.toml ~/.config/openhq/hindsight.toml   # api, bank, start/stop
hs status                     # api up?, bank, index age
~/.claude/openhq/hindsight/rebuild.py --dry-run           # what the first rebuild would send
~/.claude/openhq/hindsight/rebuild.py                     # the first rebuild (see Cost)
hs find "what did we decide about the retro day"
```

Sources checked on 2026-11-07 (latest release v1.2.0; the kit's client uses the REST paths of its OpenAPI spec). `hs` is the kit's own small client for the upstream REST API: `hs find`, `hs ask`, `hs status`, `hs start`, `hs stop`. If you already have an `hs` that answers `hs find "<question>"` with facts and their sources, keep yours: HQ only runs `hs find`.

**Cost and resources**

- **Memory.** The server loads an embedding model and a reranker on the CPU, plus PostgreSQL. Plan for a few GB of RAM: one measured setup used about 2.8 GB idle and 3.7 GB after the first recall, and took about 15 s to start. If the Mac also runs dev stacks, start the server only when you need it (`start` / `stop` in `hindsight.toml`).
- **`hs find`** (recall) makes no LLM call.
- **`hs ask`** (reflect) makes several LLM calls per question with a large prompt. One measured setup used 4 calls and 80k to 400k input tokens per question. Keep it for "why" and "what changed".
- **A rebuild** costs LLM calls for each new or changed document: fact extraction, then consolidation. The first run over a large corpus is the expensive one (one measured setup: about 420 calls for about 700 documents). After that a rebuild sends only what changed (about 10 calls on an ordinary day in the same setup).

### Rebuild automation (optional, off by default)

`~/.claude/openhq/hindsight/rebuild.py` builds the corpus and keeps the bank in step with it:

| Source | Document id (what an answer cites) |
|---|---|
| the HQ home's Claude Code memory files, plus `memory_dirs` from `hindsight.toml` | the file path, `~/...` |
| HQ decisions (`state.json`) | `decision:<n>` |
| HQ holds | `hold:H<n>` |
| HQ timeline notes, corrections, verdicts, past events | `timeline:<id>` |
| what past sessions concluded (when deja is on PATH and `deja = true`) | `deja:<harness>:<session>` |

- **What one run does.** It sends new and changed documents, then deletes the documents of memory files that are gone. Decisions, holds, notes and older recaps are never deleted. Then it waits until the server has processed everything, and writes `done` to `~/.local/state/openhq/hindsight/rebuild.log`. `hs` reads the index age from that line.
- **Exit codes.** `0` done; `75` the API does not answer (try later); `1` error; `4` the deadline (85 min) passed with work still queued; `5` new failed operations on the server.
- **Keep areas apart.** Follow [domain isolation](domains.md). A bank name alone cannot isolate services. Pinned installations require a private instance and the matching domain as the bank name, with no overrides.
- **Run it nightly (macOS).** The kit installs a LaunchAgent template, but does not load it: `~/.claude/openhq/hindsight/openhq.hindsight-rebuild.plist`. The install and remove commands are in its header comment. It runs at 03:30 at low priority. A slot that the Mac slept through runs at the next wake. Any other scheduler works too: cron, or your own job runner, with `rebuild.py` as the command.

## Turning deja and Hindsight on and off

`/openhq-setup` offers each tool only when its command (`deja`, `hs`) is on PATH. For each yes, the wizard:

- adds `@~/.claude/openhq/deja.md` or `@~/.claude/openhq/hindsight.md` to `~/.claude/CLAUDE.md`. That loads the rule: when to call the tool, open the cited source, check freshness. The rules are in `templates/claude/`, so edit them to taste;
- sets `[integrations] deja = true` / `hindsight = true` in `policy.toml`.

A no sets the key to `false`, which turns the tool off for HQ even when it is installed, and takes out the import line that the kit added. A yes for a tool that is not on PATH is recorded as `false`, and the wizard says so. Without the key (an older policy), HQ uses a tool whenever its command is on PATH. `install.sh --uninstall` takes the import lines out, as it does for the advisor. Answers-file form: `[integrations]` in `answers.example.toml`.

## GitHub CLI

Not strictly an integration, but `gh` turns on the GitHub adapter (`docs/adapters.md`). Log in with `gh auth login`. HQ only reads, unless you approve a post.
