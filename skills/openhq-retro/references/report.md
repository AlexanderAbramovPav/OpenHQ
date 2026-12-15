# Retro report template

Copy this to `~/.local/state/openhq/retros/retro-<YYYY-MM-DD>.md` and fill it. Keep each section short; link to evidence instead of pasting it.

```markdown
# Retro <YYYY-MM-DD> (<period: from> → <to>)

## The week, in your words
1. How it felt (1-5): <answer or "skipped">
2. What annoyed you: <answer or "skipped">
3. What to automate next: <answer or "skipped">
4. What to stop: <answer or "skipped">

## Last retro's fixes
| Fix (follow-up) | Criterion | Held? | Evidence |
|---|---|---|---|
| F<id> retro-verify:<slug> | <what should have changed> | yes / no | <numbers, session id> |

## Rule verdicts
| Rule (note id) | Verdict (yours) | Why |
|---|---|---|

## Numbers (scope.py stats, per domain)
- sessions <n>, turns <n>, tool errors <n> (top: <tool> <n>), denied calls <n>, tokens out <n>
- moved the wrong way since last time: <metric: before → after>

## Candidates (ranked)
| # | Category | Score | Moment (session, date, quote) | Change | Lands in | Verify criterion |
|---|---|---|---|---|---|---|
| 1 | Procedure | 3×4+3 | <id> 2026-… «…» | <one line> | <file> | <what next week's data shows> |

## Picked
| # | Decision | Agent task | Follow-up |
|---|---|---|---|
| 1 | D<n> | T<n> | F<n> retro-verify:<slug> due <date> |

Declined: <# and why>
```

Score = cost of one occurrence (1 small, 2 a wasted turn, 3 a wrong action or a lost hour) × sessions it happened in, +3 when you named it, +3 when last time's fix did not hold.
