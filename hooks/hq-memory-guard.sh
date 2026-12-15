#!/bin/sh
# OpenHQ · PostToolUse (Write|Edit|MultiEdit) hook: fail-open, local only, no network.
# - a helper script written under ~/.local/bin or ~/.claude/hooks: remind the agent to add or refresh its
#   entry in the HQ home's runbooks.md, so HQ relays the current command, not an old one
# - a memory file written under ~/.claude/projects/*/memory/ (or the same under $CLAUDE_CONFIG_DIR, as Orca's
#   Claude profiles use): run `hq.py memory-lint` on it (contradictions, missing source/verified lines)
# Registered by the HQ home's .claude/settings.json only (add it to ~/.claude/settings.json yourself for every project).
# JSON is read and written with the Python the installer recorded (no jq needed; macOS before 15 has none).
input=$(cat 2>/dev/null) || exit 0
py=$(cat "$HOME/.config/openhq/python" 2>/dev/null); [ -x "$py" ] || py=python3
f=$(printf '%s' "$input" | "$py" -c 'import json,sys; print((json.load(sys.stdin).get("tool_input") or {}).get("file_path") or "")' 2>/dev/null) || exit 0
[ -n "$f" ] || exit 0
hq="$HOME/.claude/skills/openhq/scripts/hq.py"
cfg="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
msg=""
# one memory path form, whichever Claude config dir wrote it
case "$f" in
  "$cfg"/projects/*/memory/*) f_mem="$HOME/.claude/${f#"$cfg"/}" ;;
  *) f_mem="$f" ;;
esac
case "$f_mem" in
  "$HOME"/.local/bin/*|"$HOME"/.claude/hooks/*)
    msg="Helper written ($f): if the owner or agents run it, add or refresh its entry in the HQ home's runbooks.md (owner/where/stale/source/since) the same turn; check with: $py $hq runbook --grep <name>." ;;
  "$HOME"/.claude/projects/*/memory/MEMORY.md) exit 0 ;;
  "$HOME"/.claude/projects/*/memory/*.md)
    lint=$("$py" "$hq" memory-lint "$f" 2>/dev/null) || exit 0
    [ -n "$lint" ] && [ "$lint" != "memory-lint: nothing to flag" ] && msg="memory-lint for $f (resolve contradictions now; check against the system of record):
$lint" ;;
esac
[ -n "$msg" ] || exit 0
printf '%s' "$msg" | "$py" -c 'import json,sys; print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": sys.stdin.read()}}))'
exit 0
