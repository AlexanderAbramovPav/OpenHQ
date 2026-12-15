#!/bin/sh
# OpenHQ installer.
#
#   ./install.sh                 install or upgrade (idempotent; your edited files are kept or backed up)
#   ./install.sh --dry-run       print what it would do, change nothing
#   ./install.sh --home DIR      the HQ home folder (default ~/openhq)
#   ./install.sh --uninstall     remove what the kit installed (your edited files stay; add --purge-state to
#                                also delete HQ's state in ~/.local/state/openhq)
#   ./install.sh --update        git pull this checkout (fast-forward), show what changed, reinstall
#   ./install.sh --python PATH   use this Python (3.11+) instead of searching
#
# Then run the setup wizard: open Claude Code in the HQ home and type /openhq-setup, or run
#   python3 ~/.claude/skills/openhq-setup/scripts/setup.py apply --answers answers.toml
set -eu
here=$(cd "$(dirname "$0")" && pwd)

want=""
prev=""
for a in "$@"; do
  [ "$prev" = "--python" ] && want="$a"
  prev="$a"
done

ok() { [ -n "$1" ] && command -v "$1" >/dev/null 2>&1 && "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; }

if [ -n "$want" ] && ! ok "$want"; then
  echo "openhq: --python $want is not a Python 3.11 or newer" >&2
  exit 2
fi
py=""
for c in "$want" "${OPENHQ_PYTHON:-}" python3.14 python3.13 python3.12 python3.11 \
         /opt/homebrew/bin/python3 /usr/local/bin/python3 "$HOME/.local/bin/python3" python3; do
  if ok "$c"; then py=$(command -v "$c"); break; fi
done
if [ -z "$py" ]; then
  echo "openhq: needs Python 3.11 or newer (macOS ships 3.9 as python3)." >&2
  echo "  install one: brew install python   (or: uv python install 3.12)" >&2
  echo "  then rerun ./install.sh, or pass --python /path/to/python3.12" >&2
  exit 2
fi
exec "$py" "$here/installer/install.py" --kit "$here" "$@" --python "$py"  # last: the vetted one wins
