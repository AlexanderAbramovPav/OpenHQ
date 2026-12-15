#!/bin/sh
# OpenHQ · PreToolUse hook for the HQ session only (registered in the HQ home's .claude/settings.json, matcher
# `mcp__.*`). HQ never sends, posts, replies, forwards, comments or schedules a message through an MCP tool: it gives
# you the text inline and you send it. Any MCP tool whose own name has one of those verbs as a word (send_message,
# post_message, reply_to_thread, schedule_message, chat_postMessage, add_comment, …) is denied; reads pass.
# Standalone on purpose: plain sh and sed, no Python and no hq.py import, so a broken engine can never turn it off.
# To let HQ send through one tool, add its full name to HQ_SEND_ALLOW (space separated) in the HQ home's settings env.
input=$(cat 2>/dev/null) || exit 0
tool=$(printf '%s' "$input" | tr '\n' ' ' | sed -n 's/.*"tool_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
case "$tool" in mcp__*) ;; *) exit 0 ;; esac
for t in $HQ_SEND_ALLOW; do [ "$t" = "$tool" ] && exit 0; done
# the tool's own name (after mcp__<server>__) as words: camelCase and - split, lower case (chat_postMessage ->
# chat post message). Whole words only, so get_sender_info or postgres_query pass.
words=$(printf '%s' "${tool#mcp__*__}" | sed 's/\([a-z0-9]\)\([A-Z]\)/\1_\2/g' | tr 'A-Z-' 'a-z_' | tr '_' ' ')
first=${words%% *}
case " $first " in *" get "*|*" list "*|*" read "*|*" search "*|*" fetch "*|*" find "*|*" view "*|*" show "*|*" download "*) exit 0 ;; esac
hit=""
case " $words " in
  *" send "*|*" post "*|*" reply "*|*" forward "*|*" publish "*|*" broadcast "*) hit=1 ;;
  *" schedule message "*|*" schedule messages "*|*" scheduled message "*|*" schedule "*" message "*) hit=1 ;;
  *" comment "*|*" comments "*) case " $first " in *" add "*|*" create "*|*" update "*|*" write "*) hit=1 ;; esac ;;
esac
[ -n "$hit" ] || exit 0
printf '%s\n' "{\"hookSpecificOutput\":{\"hookEventName\":\"PreToolUse\",\"permissionDecision\":\"deny\",\"permissionDecisionReason\":\"OpenHQ never sends messages itself ($tool). Give the user the text inline in a fenced code block and let them send it. To allow this one tool, add it to HQ_SEND_ALLOW in the HQ home's .claude/settings.json env.\"}}"
exit 0
