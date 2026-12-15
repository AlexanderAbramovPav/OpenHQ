#!/bin/sh
# Use the installer's Python (tomllib requires 3.11+). Fail closed on a broken hook.
py=$(cat "$HOME/.config/openhq/python") || exit 2
"$py" "$HOME/.claude/skills/openhq/scripts/hq_domain.py" "$@" || exit 2
