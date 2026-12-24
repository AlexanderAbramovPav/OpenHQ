#!/usr/bin/env bash
# OpenHQ · optional global PreToolUse(Bash) hook (the setup wizard offers it; `install.sh --uninstall` removes it).
# Agents commit in their own worktrees; these are the usual silent ways a branch gets damaged:
# - `git commit` / `git push` while a changed file still carries merge-conflict markers (<<<<<<< / >>>>>>> / |||||||)
#   is refused;
# - a commit that skips the pre-commit hooks (`--no-verify`, `-n`, LEFTHOOK=0, HUSKY=0) is refused;
#   prefix ALLOW_NO_VERIFY=1 when you mean it;
# - before a git command that takes the index lock, an empty index.lock older than 60 s that no process holds open
#   (lsof) is removed, and the hook says so (a killed git leaves one behind and every later commit fails).
# Fails open on any tooling error, so it never blocks unrelated work. JSON goes through the kit's Python (no jq).
set -u
py=$(cat "$HOME/.config/openhq/python" 2>/dev/null); [ -x "$py" ] || py=python3
input=$(cat 2>/dev/null || true)
cmd=$(printf '%s' "$input" | "$py" -c 'import json,sys; print((json.load(sys.stdin).get("tool_input") or {}).get("command") or "")' 2>/dev/null) || exit 0
[ -n "$cmd" ] || exit 0
note=""

emit() {  # $1 = deny reason (empty: only the note)
  NOTE="$note" REASON="$1" "$py" -c '
import json, os
r, n = os.environ["REASON"], os.environ["NOTE"]
if r:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                      "permissionDecisionReason": (n + "\n" + r) if n else r}}))
elif n:
    print(json.dumps({"systemMessage": n, "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": n}}))'
  exit 0
}

# The code pack of the project (policy.toml, `hq.py rules --project`): off = these refusals are off there too. Asked only
# when something is about to be refused; without a readable answer the guard keeps guarding.
rule_on() {
  "$py" "$HOME/.claude/skills/openhq/scripts/hq.py" rule-on "$1" --cwd "${workdir:-$PWD}" >/dev/null 2>&1
  [ $? -ne 1 ]
}

workdir=$(printf '%s' "$cmd" | sed -nE 's/^[[:space:]]*cd[[:space:]]+([^;&|[:space:]]+).*/\1/p; s/.*git[[:space:]]+-C[[:space:]]+([^;&|[:space:]]+).*/\1/p' | head -1)
workdir=${workdir/#\~/$HOME}

if printf '%s' "$cmd" | grep -qE '(^|[;&|[:space:]])git([[:space:]]+-C[[:space:]]+[^;&|[:space:]]+)?[[:space:]]+(commit|checkout|switch|rebase|stash|cherry-pick|reset|add|merge|pull|branch[[:space:]]+-f)([[:space:]]|$)'; then
  note=$(
    [ -n "$workdir" ] && [ -d "$workdir" ] && cd "$workdir" 2>/dev/null
    lock=$(git rev-parse --path-format=absolute --git-path index.lock 2>/dev/null) || exit 0
    [ -f "$lock" ] && [ ! -s "$lock" ] || exit 0
    mtime=$(stat -f %m "$lock" 2>/dev/null || stat -c %Y "$lock" 2>/dev/null) || exit 0
    age=$(( $(date +%s) - mtime ))
    [ "$age" -gt 60 ] || exit 0
    command -v lsof >/dev/null 2>&1 || exit 0
    holders=$(lsof -t -- "$lock" 2>/dev/null; echo "rc=$?")
    [ "$holders" = "rc=1" ] || exit 0
    rm -f "$lock" && echo "git-guard: removed a stale empty $lock (${age}s old, no process holds it)."
  )
fi

printf '%s' "$cmd" | grep -qE '(^|[;&|[:space:]])git([[:space:]]+-C[[:space:]]+[^;&|[:space:]]+)?[[:space:]]+(commit|push)([[:space:]]|$)' || emit ""
is_commit=0
printf '%s' "$cmd" | grep -qE '(^|[;&|[:space:]])git([[:space:]]+-C[[:space:]]+[^;&|[:space:]]+)?[[:space:]]+commit([[:space:]]|$)' && is_commit=1

if [ "$is_commit" = 1 ] && ! printf '%s' "$cmd" | grep -q 'ALLOW_NO_VERIFY=1'; then
  if printf '%s' "$cmd" | grep -qE '(LEFTHOOK|HUSKY)=(0|false)' \
    || printf '%s' "$cmd" | grep -qE 'git([[:space:]]+-C[[:space:]]+[^;&|[:space:]]+)?[[:space:]]+commit[^;&|]*[[:space:]](--no-verify|-n|-[a-zA-Z]*n[a-zA-Z]*)([[:space:]]|$)'; then
    rule_on no-skipped-checks || emit ""
    emit "BLOCKED: this commit skips the pre-commit hooks (--no-verify / -n / LEFTHOOK=0 / HUSKY=0), so the repo's own checks never run. Commit normally and fix what they report. If you really mean to skip them, prefix ALLOW_NO_VERIFY=1. (~/.claude/hooks/git-guard.sh)"
  fi
fi

[ -n "$workdir" ] && [ -d "$workdir" ] && cd "$workdir" 2>/dev/null
top=$(git rev-parse --show-toplevel 2>/dev/null) || emit ""
cd "$top" || emit ""
base=$(git merge-base HEAD '@{upstream}' 2>/dev/null || git merge-base HEAD origin/HEAD 2>/dev/null || true)
changed=$( { git diff --name-only HEAD 2>/dev/null; git diff --name-only --cached 2>/dev/null
             [ -n "$base" ] && git diff --name-only "$base" HEAD 2>/dev/null; } | sort -u )
hits=""
while IFS= read -r f; do
  [ -n "$f" ] && [ -f "$f" ] || continue
  grep -qE '^(<{7}|>{7}|\|{7}) ' -- "$f" 2>/dev/null && hits="$hits
  $f"
done <<< "$changed"
[ -n "$hits" ] && ! rule_on code && emit ""
[ -n "$hits" ] && emit "BLOCKED: leftover merge-conflict markers (<<<<<<< / >>>>>>>) in files about to be committed or pushed:$hits
Resolve the conflict in each file, then retry. (~/.claude/hooks/git-guard.sh)"
emit ""
