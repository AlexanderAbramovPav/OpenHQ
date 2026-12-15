# PR audit (the user's open PRs: labels, reviewers, pings)

Run it when the user asks for a check of all open PRs, and before any proposal about one PR. A pause the user asked for can live only in a closed decision; the audit must find it before it applies a generic rule.

## Step 0: what was already decided (per PR, before anything else)

1. `hq.py hold list --ref '#N'`: an active hold wins over every generic rule below. Don't propose against it, don't ping its reviewers, don't change its draft state or milestone.
2. `hq.py dossier N`: holds, every past decision and follow-up (closed ones with their notes), journal notes, memory files and the graph for the PR.
3. A GitHub state that looks wrong may be deliberate: a convert-to-draft or a removed reviewer by the user is a decision, not drift. Find its reason before you propose to undo it.

`decision open` refuses a proposal that names a held PR (exit 2). Pass `--ack-hold H<n>` only after reading the hold.

## Step 1: metadata

- **Labels**: compare them with the current diff and the repo's labeler config; remove what no longer applies only with the user's go.
- **Reviewers** per the repo's own rules (CODEOWNERS, contributing guide). A reviewer the user removed stays removed. After approval it goes to policy `[github] qa_team` if set.
- **Milestone**: in a stack, a PR's milestone is never earlier than the milestones of the PRs below it.

## Step 2: pings

- A pending review request at least 2 working days old with no review since: a short @-mention ping draft in the user's voice. At most one ping every 2 working days per PR and reviewer; `hq.py ping-log --pr N --person LOGIN` after it is posted.
- Never ping on a held PR. `graph blocked` marks those `[ON HOLD … don't ping]`.

## Report

One line per finding: what was wrong → what HQ did, or the go-N proposal. Then one line each: which PRs are fine, which are on hold, who got a ping draft, and when the next ping is allowed.
