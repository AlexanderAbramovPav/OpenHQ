#!/bin/sh
# OpenHQ · optional backup of what HQ has learned (docs/backup.md). OFF until you schedule it yourself.
#   sh ~/.claude/openhq/backup/hq-backup.sh <dest dir>     # or put the dir in ~/.config/openhq/backup-dest
# Copies HQ's state, the HQ home (policy, runbooks), the kit's config, your briefs and the projects' memory folders to
# <dest>/<path under your home>. Set BACKUP_TRANSCRIPTS=1 to add Claude Code's session transcripts (large).
# <dest> holding a git repo: the copy is scanned with gitleaks first and committed only when it finds nothing
# (no gitleaks: no commit); BACKUP_PUSH=1 also pushes, to whatever remote you set. Keys and logins are never copied:
# they stay in your Keychain (runbooks.md: secret-entry).
# Exit 0 = done, 75 = <dest> is not there now (an unmounted disk): try again at the next slot, 1 = a real error.
set -u
dest=${1:-$(cat "$HOME/.config/openhq/backup-dest" 2>/dev/null)}
dest=$(printf '%s' "$dest" | sed "s|^~|$HOME|")
[ -n "$dest" ] || { echo "hq-backup: no destination (argument or ~/.config/openhq/backup-dest)" >&2; exit 1; }
[ -d "$dest" ] || { echo "hq-backup: $dest is not there now; next slot" >&2; exit 75; }
case "$dest/" in "$HOME/.local/state/openhq/"*|"$HOME/.claude/"*) echo "hq-backup: $dest is inside what it backs up" >&2; exit 1 ;; esac
claude=${CLAUDE_CONFIG_DIR:-$HOME/.claude}
hqhome=$(cat "$HOME/.config/openhq/home" 2>/dev/null || echo "$HOME/openhq")

copy() {  # $1 = a dir or file under $HOME
  src=$1
  [ -e "$src" ] || return 0
  case "$src" in "$HOME"/*) rel=${src#"$HOME"/} ;; *) echo "hq-backup: skip $src (not under your home)" >&2; return 0 ;; esac
  if [ -d "$src" ]; then
    mkdir -p "$dest/$rel" && rsync -a --delete --exclude '.git/' --exclude '.env*' --exclude '*.bak-openhq-*' \
      "$src/" "$dest/$rel/" || return 1
  else
    mkdir -p "$dest/$(dirname "$rel")" && cp -p "$src" "$dest/$rel" || return 1
  fi
  n=$((n + 1))
}

n=0; fail=0
for p in "$HOME/.local/state/openhq" "$hqhome" "$HOME/.config/openhq" "$HOME/.claude/openhq" \
         "$claude/CLAUDE.md" "$claude/settings.json" "$claude"/projects/*/memory; do
  copy "$p" || fail=1
done
if [ "${BACKUP_TRANSCRIPTS:-0}" = 1 ]; then
  for p in "$claude"/projects/*; do [ -d "$p" ] && { copy "$p" || fail=1; }; done
fi
[ "$fail" = 0 ] || { echo "hq-backup: a copy failed" >&2; exit 1; }

if [ -d "$dest/.git" ]; then
  command -v gitleaks >/dev/null 2>&1 || { echo "hq-backup: copied $n paths; no gitleaks, so no commit (brew install gitleaks)" >&2; exit 1; }
  gitleaks dir --no-banner --redact "$dest" >/dev/null 2>&1 || {
    echo "hq-backup: gitleaks found a possible secret in $dest; nothing committed. Look: gitleaks dir --redact $dest" >&2; exit 1; }
  git -C "$dest" add -A && { git -C "$dest" diff --cached --quiet || git -C "$dest" commit -q -m "hq-backup $(date +%Y-%m-%d)"; } || exit 1
  [ "${BACKUP_PUSH:-0}" = 1 ] && { git -C "$dest" push -q || exit 1; }
fi
echo "hq-backup: $n paths to $dest"
