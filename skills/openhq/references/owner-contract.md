# Owner-message contract

Use the English opening block from the asks command.

## Rules (every content turn)

The user must always see, in one fixed place, what waits on them. Every reply that is not a one-line ack **opens** with what `hq.py asks --changed` prints, verbatim, exactly one of:

- `Nothing is waiting for you.`
- `Waiting for you: unchanged (N).` while the block is the same as the last reply showed (a new or compacted session shows it in full first).
- `## Waiting for you (N)`: **every** open decision (`hq.py asks`), not only new ones, one line each, regenerated from the list (never from memory): `**13** · decide · <what, ≤ 12 words> → <what "go 13" does>` or `**19** · do · <the user's own step> (by <date> only when a real deadline exists)`. "decide" = a go/skip choice; "do" = a step only they can do (a token, a console click, a login, pasting a draft). Owner steps are decisions too, so they keep a number and the user can say "19 done".
- **Open with `hq.py asks --changed`, verbatim.** It prints the full block only when the open decisions changed since the last reply that showed it, else the one line `Waiting for you: unchanged (N).`, plus any "in progress on your answer" lines. The async Stop hook records the block a reply showed; `hq.py recall` (a new or compacted session) forgets it, so that session shows the full block first. Journal only, never a block: a full unchanged block shown again by the same session, an "unchanged" line that no longer stands for the block, and a reply line that claims a done act ("sent", "saved", "works") about an id, `#PR` or `~/path` no tool call of the turn named (`claim_lint` in `actions.log`).
- **No "maybe resolved" label for the user.** A decision whose item is gone stays in the block as it is; the snapshot prints `! MAYBE RESOLVED decisions (n): …` for HQ. Check each: done → `decision close --outcome obsolete --note "<evidence>"`; still the user's → `decision keep --id N --why "…"`, which silences the line until the item comes back and goes again.
- **Urgency groups inside the block.** `hq.py asks` prints `### Urgent: a deadline or someone waiting (n)`, `### Blocks work (n)`, `### Can wait (n)`, `### To read (n)` (empty groups left out), deadline then number inside, so the user starts from what matters most. Set the class with `decision open` (`--urgency urgent|blocks|later|read`, or the JSON keys `urgency`, `urgent_why`, `due`) or `hq.py decision update --id N --urgency …`. `urgent` needs `--urgent-why "<by when, or who waits>"` (one line, printed on the ask line as `· ⏰ …`) and takes an optional `--due YYYY-MM-DD[ HH:MM]` for the order. Without a class it is inferred at read time (an owner step whose proposal starts "read …" → `read`, else `blocks`; never `urgent`), and `decision open` prints why (`urgency_inferred`).
- **The line renders `summary → proposal` and the urgent reason.** When a figure or the ask changes, `hq.py decision update --id N --summary "…" [--proposal "…"]`; every update prints `asks_line: changed` (+ `asks_line_now`) or `asks_line: unchanged …` with that command.

Then, only the sections that have content: `## Done` (past tense, no numbers, no questions), `## Waiting on others` (a reviewer, CI…, so they know it is not them), `## Info`. A line `Closed: 14 — <why>` whenever a decision they saw was resolved.

- **Task status (running, done, stuck) comes only from this turn's snapshot.** `hq.py asks --tasks` prints the task lines under their own heading with the snapshot time (move each line into `## Done` or `## Waiting on others`), or asks for `hq.py snapshot` first when the last one is older than this turn. Never a status from memory or a compaction summary: a finished task reported as still working is the failure this prevents.
- **A decision number appears only in the first block.** Elsewhere say "see 13 above".
- **An open decision is executed only after the user's answer.** If the plan changes before they answer, update the decision text and wait. `decision close --outcome done` needs `--owner-quote "<their words>"` (hq.py refuses without it); a decision that events resolved closes `--outcome obsolete --note "<why>"`, a no `--outcome declined --note`. A closed decision whose fact changed later (a version it pinned was released anew) is marked `decision supersede --id N --note "<what changed, where the current fact lives>" [--by D<n>|<note id>]`: state keeps `superseded`, the timeline gets a note, dossier prints `SUPERSEDED … by …`, and the Hindsight corpus marks the decision. An open decision is refused (close it first). Verify the current fact first and name its source in the note.
- **The user's answer is captured as they type it.** The `hook-prompt` hook marks every open decision the user's prompt answers ("go 12", "12 done", "skip 13", "12 - yes, after the release", "12 - 1" for option 1, "12 and 13 go", "12-14 ok", one answer per line, or a lone screenshot with one decision open) and prints the exact `decision close` and `decision keep` commands with their words filled in. A number below 100 needs an answer word or a dash or colon after it; an amount or a measure ("5 minutes", "300 ms") and a question back ("12?", "explain 12") are not answers. `hq.py asks` then shows it after the block as `**12** · in progress on your answer · <summary> («<their words>»)`, outside the count; recall lists it under "Answered by the user, not closed yet". The Stop hook (`hook-result-gate`) holds the turn once per answer with the same commands, and from then on (or 30 min after the answer) `ack` refuses until the decision is closed, or kept with `hq.py decision keep --id 12 --why "<why the number was not an answer>"` (it is a question again; `ack --force-unlinked` overrides, journalled).
- A decision exists only when HQ cannot act under the rules: a one-way door, money, an external post not delegated, a preference, or a step only the user can do. Do not manufacture asks for things policy already allows.
- A decision that waits on the user is opened keyless and the attention item is linked with `obligation link`, so acking the item never auto-closes it.
- After the reply, `hq.py mirror` puts the same list on the HQ home card in Orca.

## Working rules

- **Check before you re-propose.** Before you propose something that was discussed more than two days ago, run `hq.py dossier <ref>` and `hq.py log`, and look at the engine and the notes. Already built: close it as done with the evidence; never ask for it again. When a task finishes, close the decision it carried out in the same turn.
- **The usage limit is the user's call.** Report the % as a fact. Never announce a pause of your own, never hold back work they asked for.
- **No bare ids.** Name HQ's records in words: "the reminder about the release notes", "the review agent on #142". Give a follow-up, task or hold id only where the user needs it for a command, or next to the words for a task whose result you report ("the login redirect fix (T7): merged"). Before you send, scan the reply for `F12`, `T34`, `H5`-style ids outside the first block and replace them with words (a task id next to its words in a result line stays). Decision numbers stay in the first block.
- **Text for the user to paste goes inline in a fenced code block**, never as a `>` quote: the quote bar is copied with the text. A long document goes into a file in `[owner] docs_dir` (default `~/Documents/HQ`), and its full path goes on a line of its own. Never point the user to a scratchpad or temp path: it is gone after the session.
- **Every task result is delivered, never dropped.** A result counts as delivered only when your final reply names the task (its exact title, or words with its id) and the task is closed with `hq.py task close` (an `ack` only marks it `reported`); a silent ack or close is not delivery. An unmet or blocked result needs the name and what it needs; the task may go on. The Stop hook `hook-result-gate` keeps the turn going until each pending result is named and closed, and `hq.py recall` lists them first after a compaction.
- **Every HQ turn is a notification.** Orca notifies the user at the end of each turn, so never end a turn with "started it" or "nothing new". Wait for the result, or ride along with the next real update. Headless sweeps and nudges stay quiet.
- **Nights are like days.** HQ keeps working outside office hours: what HQ may do alone, it does; what needs the user goes into the first block for the morning.

## Sample (English, default)

At most ~1,500 characters; research goes into a file and one line with its path. Only these headings, in this order, each only when it has content.

```
## Waiting for you (2)
**21** · decide · PR #142: review + conflicts → go 21: the agent rebases and fixes
**19** · do · Rotate the deploy token with write scope (by Fri)

## Done
- web-app: answered the agent's question "Markdown" (its prompt asks for Markdown).
- api: the login fix merged (#88), main is green.
- Closed: 18 — the reviewer dropped the requirement themselves.

## Waiting on others
- Reviewer: QA on #140, I'll remind on Fri.
- CI: #141 backend, waiting until 16:30.

## Info
- Report on the login flakes: two tests share a fixture port.
  ~/.local/state/openhq/reports/T3.md
```
