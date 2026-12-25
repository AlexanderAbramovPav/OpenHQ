#!/bin/sh
# Real install test in a throwaway HOME: install -> wizard (answers file) -> tests with the installed Python ->
# dry-run snapshot + cycle against a fake Orca -> idempotent reinstall -> uninstall -> nothing left.
#   sh tests/sandbox.sh            (prints a log; exit 0 = passed; KEEP=1 keeps the sandbox)
set -eu
kit=$(cd "$(dirname "$0")/.." && pwd)
SB=$(cd "$(mktemp -d "${TMPDIR:-/tmp}/openhq-sandbox.XXXXXX")" && pwd -P)  # no // and no /var -> /private/var surprises
real_home=$HOME
export HOME="$SB" CLAUDE_CONFIG_DIR="$SB/.claude"
unset OPENHQ_DOMAIN OPENHQ_HOME OPENHQ_STATE OPENHQ_POLICY OPENHQ_CONFIG ANTHROPIC_API_KEY 2>/dev/null || true
step() { printf '\n== %s\n' "$*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }
cleanup() { [ "${KEEP:-0}" = 1 ] && echo "sandbox kept: $SB" || rm -rf "$SB"; }
trap cleanup EXIT

# a fake `orca` first on PATH (read commands from the fixture; `repo add/list` answer ok)
mkdir -p "$SB/bin"
cat > "$SB/bin/orca" <<SH
#!/bin/sh
case "\$1 \$2" in
  "repo list") echo '{"ok":true,"result":{"repos":[]}}' ;;
  "repo add") echo '{"ok":true,"result":{"repo":{"id":"r-sandbox"}}}' ;;
  *) exec "$kit/skills/openhq/tests/fake_orca.py" "\$@" ;;
esac
SH
chmod +x "$SB/bin/orca"
# fake optional tools: `deja`, `hs`, `firecrawl`, `context-mode` (the fake `orca` makes browser QA detectable): the wizard detects them; recall reads `deja last` and `deja show`
cat > "$SB/bin/deja" <<'SH'
#!/bin/sh
case "$1" in
  --version) echo "deja 0.0.0-sandbox" ;;
  last) echo '{"sessions":[{"harness":"claude","id":"sb-1","project":"openhq","updated":"2026-11-06T09:00:00Z","title":"t"}]}' ;;
  show) echo '{"window":{"total":1},"session":{"messages":[{"role":"assistant","text":"Sandbox recap line: the retro moved to Monday."}]}}' ;;
  *) echo "deja stub: $*" ;;
esac
SH
for t in hs firecrawl context-mode; do printf '#!/bin/sh\necho "%s stub: $*"\n' "$t" > "$SB/bin/$t"; done
chmod +x "$SB/bin/deja" "$SB/bin/hs" "$SB/bin/firecrawl" "$SB/bin/context-mode"
export PATH="$SB/bin:$PATH" ORCA_CLI_COMMAND="$SB/bin/orca"

step "0. --home refusals (nothing written)"
for bad in "$SB" "$SB/.claude/hq" "relative/hq" "/tmp/hq-outside" "$kit/hq"; do
  if sh "$kit/install.sh" --home "$bad" >/dev/null 2>"$SB/err.txt"; then fail "--home $bad was accepted"; fi
  sed 's/^/  /' "$SB/err.txt"
done
[ ! -e "$SB/.config/openhq" ] || fail "a refused install wrote config"
rm -f "$SB/err.txt"

step "1. install (HOME=$SB)"
sh "$kit/install.sh" | tail -3
py=$(cat "$SB/.config/openhq/python")
"$py" -c 'import sys; print("python", sys.version.split()[0])'
for f in .claude/skills/openhq/scripts/hq.py .claude/skills/openhq-retro/SKILL.md .claude/skills/openhq-setup/scripts/setup.py \
         .claude/openhq/agent-deny.json .claude/openhq/advisor.md .claude/openhq/deja.md .claude/openhq/hindsight.md \
         .claude/openhq/firecrawl.md .claude/openhq/context-mode.md .claude/openhq/browser-qa.md \
         .claude/openhq/hindsight/hs .claude/openhq/hindsight/rebuild.py .claude/hooks/hq-memory-guard.sh \
         .claude/hooks/hq-send-guard.sh .claude/hooks/git-guard.sh .claude/openhq/backup/hq-backup.sh \
         .claude/openhq/watchdog/openhq.watchdog.plist .claude/skills/openhq-retro/scripts/lost.py \
         .claude/openhq/root-cause-first.md .claude/openhq/brief-review.md openhq/knowledge/index.md openhq/openhq \
         openhq/CLAUDE.md openhq/.claude/settings.json openhq/policy.toml openhq/rules.own.toml .claude/skills/openhq/rules.toml openhq/.git; do
  [ -e "$SB/$f" ] || fail "missing $f"
done
grep -q '"Stop"' "$SB/openhq/.claude/settings.json" || fail "no Stop hook in the home settings"
[ ! -e "$SB/.claude/settings.json" ] || ! grep -q hook-stop "$SB/.claude/settings.json" || fail "global Stop hook"
grep -q 'hq-send-guard.sh' "$SB/openhq/.claude/settings.json" || fail "no send guard in the home settings"
grep -q 'hq_pipe_guard.py' "$SB/openhq/.claude/settings.json" || fail "no pipe guard in the home settings"
[ ! -e "$SB/.claude/settings.json" ] || ! grep -q hq_pipe_guard "$SB/.claude/settings.json" || fail "global pipe guard"
printf '{"cwd":"%s","tool_input":{"command":"python3 hq.py ack | tail"}}' "$SB/openhq" \
  | CLAUDE_PROJECT_DIR= python3 "$SB/.claude/skills/openhq/scripts/hq_pipe_guard.py" \
  | grep -q '"deny"' || fail "pipe guard did not deny in the HQ home"
for h in hook-precompact hook-postcompact hook-rules-start hook-pack-rules; do
  grep -q "$h" "$SB/openhq/.claude/settings.json" || fail "no $h in the home settings"
  [ ! -e "$SB/.claude/settings.json" ] || ! grep -q "$h" "$SB/.claude/settings.json" || fail "global $h hook"
done
[ ! -e "$SB/.claude/settings.json" ] || ! grep -q git-guard "$SB/.claude/settings.json" || fail "git guard registered before the wizard"
printf '{"tool_name":"mcp__chat__send_message"}' | sh "$SB/.claude/hooks/hq-send-guard.sh" | grep -q '"deny"' || fail "send guard did not deny"
echo "files in place; Stop, compaction hooks, send and pipe guards only in the home settings; no global hook yet"

step "2. wizard, non-interactive (answers file)"
mkdir -p "$SB/Dev/web-app" && git -C "$SB/Dev/web-app" init -q
printf '{"model": "opus"}\n' > "$SB/.claude/settings.json"
cat > "$SB/answers.toml" <<'TOML'
[owner]
language = "en"
retro_day = "mon"
retro_time = "10:00"

[defaults]
autonomy = "approve"

[[projects]]
path = "~/Dev/web-app"
autonomy = "full"

[github]
enabled = true

[advisor]
enable = true
model = "opus"

[integrations]
deja = true
hindsight = true
firecrawl = true
context_mode = true
browser_qa = true

[automations]
off = ["pulse"]

[claude]
keep_transcripts_days = 36500

[hooks]
git_guard = true
task_recall = true

[orca]
register_home = true
register_projects = true
TOML
"$py" "$SB/.claude/skills/openhq-setup/scripts/setup.py" check >/dev/null && echo "check: ready" || echo "check: not ready (ok here: claude may be missing)"
"$py" "$SB/.claude/skills/openhq-setup/scripts/setup.py" apply --answers "$SB/answers.toml" --dry-run
"$py" "$SB/.claude/skills/openhq-setup/scripts/setup.py" apply --answers "$SB/answers.toml"
grep -q '^language = "en"' "$SB/openhq/policy.toml" || fail "language not set"
grep -q '"advisorModel": "opus"' "$SB/.claude/settings.json" || fail "advisorModel not set"
grep -qx '@~/.claude/openhq/advisor.md' "$SB/.claude/CLAUDE.md" || fail "advisor rule not imported"
"$py" "$SB/.claude/skills/openhq-setup/scripts/setup.py" check | "$py" -c 'import json,sys; d=json.load(sys.stdin); n=("deja","hindsight","firecrawl","context_mode","browser_qa"); assert all(d[k]["ok"] for k in n), d; print("check: all 5 optional tools detected (stubs + fake orca)")'
for r in deja:deja hindsight:hindsight firecrawl:firecrawl context-mode:context_mode browser-qa:browser_qa; do
  grep -qx "@~/.claude/openhq/${r%%:*}.md" "$SB/.claude/CLAUDE.md" || fail "${r%%:*} rule not imported"
  grep -q "^${r##*:} = true" "$SB/openhq/policy.toml" || fail "[integrations] ${r##*:} not recorded"
done
echo "5 integrations: rules imported, [integrations] recorded"
grep -q '"cleanupPeriodDays": 36500' "$SB/.claude/settings.json" || fail "cleanupPeriodDays not set"
grep -q 'git-guard.sh' "$SB/.claude/settings.json" || fail "git guard not registered"
grep -q 'hq.py\\" task-recall' "$SB/.claude/settings.json" || fail "task-recall hook not registered"
grep -q 'hq.py\\" hook-task-precompact' "$SB/.claude/settings.json" || fail "task PreCompact hook not registered"
echo "transcript retention set; git guard and task hooks registered globally (on yes)"
"$py" "$SB/.claude/skills/openhq-setup/scripts/setup.py" add-project --path "$SB/Dev/web-app" --name web-app --autonomy full
"$py" "$SB/.claude/skills/openhq-setup/scripts/setup.py" apply --answers "$SB/.config/openhq/answers.toml" | grep -v '^= .* already in Orca$\|^+ .* added to Orca$' || true

step "3. tests (kit checkout, the installed Python; tests are not installed)"
[ ! -e "$SB/.claude/skills/openhq/.ruff_cache" ] || fail "local tool cache was installed"
[ ! -e "$SB/.claude/skills/openhq/tests" ] || fail "tests/ was installed"
for s in openhq openhq-retro openhq-setup; do
  (cd "$kit/skills/$s" && "$py" -m unittest discover -s tests > "$SB/t.log" 2>&1) || { grep -A12 "^ERROR:\|^FAIL:" "$SB/t.log"; fail "$s tests"; }
  grep -E "^Ran|^OK" "$SB/t.log" | tr '\n' ' ' | sed "s/^/$s: /"; echo
done
find "$kit/skills" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true

step "4. dry-run snapshot, cycle and recall against the fake Orca"
hq="$SB/.claude/skills/openhq/scripts/hq.py"
export OPENHQ_DRY_RUN=1
"$SB/openhq/openhq" pause --reason "sandbox" | grep -q PAUSED || fail "pause wrapper"
"$SB/openhq/openhq" asks | grep -q PAUSED || fail "pause missing from briefing"
"$SB/openhq/openhq" resume | grep -q resumed || fail "resume wrapper"
(cd "$SB/openhq" && "$py" "$hq" snapshot --format brief --no-pr --no-inbox | head -15)
(cd "$SB/openhq" && "$py" "$hq" snapshot --format cycle --no-pr --no-inbox | head -8)
(cd "$SB/openhq" && "$py" "$hq" recall | head -12)
(cd "$SB/openhq" && "$py" "$hq" recall) | grep -q "Sandbox recap line: the retro moved to Monday." || fail "recall has no deja block from the stub"
echo "recall: deja block from the stub"
"$py" "$SB/.claude/openhq/hindsight/rebuild.py" --dry-run | head -2
"$SB/.claude/openhq/hindsight/hs" status >/dev/null 2>&1 && fail "hs status said up with no server" || echo "kit hs: exit 3 with no server (expected)"
"$py" "$hq" retro status --json | head -c 300; echo
[ -d "$SB/.local/state/openhq/dry-run" ] && echo "dry-run state: ~/.local/state/openhq/dry-run"
unset OPENHQ_DRY_RUN

step "4b. rule packs: a notes project gets no code rule, a safety rule stays on"
cp "$SB/openhq/policy.toml" "$SB/before-rules"
printf '\n[repo.journal]\nkind = "notes"\nrules_off = ["secrets"]\n' >> "$SB/openhq/policy.toml"
(cd "$SB/openhq" && ./openhq rules --project journal) > "$SB/rules.txt" || fail "rules --project"
grep -q '^\[off\] tests ' "$SB/rules.txt" || fail "the notes project still gets the test rule"
grep -q '^\[on\]  secrets ' "$SB/rules.txt" || fail "a safety rule went off"
grep -q 'secrets is a safety rule and stays on' "$SB/rules.txt" || fail "the refused switch was not said"
(cd "$SB/openhq" && ./openhq rules --hq) | grep -q '^\[on\]  ci-evidence ' || fail "the HQ session lost the code pack"
head -3 "$SB/rules.txt"
mv "$SB/before-rules" "$SB/openhq/policy.toml"
rm -f "$SB/rules.txt"

step "4c. domain pin in the isolated install"
cp "$SB/openhq/policy.toml" "$SB/before-pin"
printf 'work\n' > "$SB/.config/openhq/domain"
printf '[repo.openhq]\ndomain = "work"\n' >> "$SB/openhq/policy.toml"
sed '/^\[repo.web-app\]$/a\
domain = "work"
' "$SB/openhq/policy.toml" > "$SB/scoped"
mv "$SB/scoped" "$SB/openhq/policy.toml"
(cd "$SB/openhq" && OPENHQ_DOMAIN=work "$py" "$hq" asks --write-files)
[ -f "$SB/.local/state/openhq/owner-questions.md" ] || fail "domain mirror missing"
if OPENHQ_DOMAIN=personal "$py" "$hq" asks > "$SB/err.txt" 2>&1; then fail "foreign session accepted"; fi
grep -q 'domain mismatch' "$SB/err.txt" || fail "unexpected refusal"
printf '{"cwd":"%s","tool_name":"Read","tool_input":{"file_path":"../../foreign"}}' "$SB/openhq" \
  | sh "$SB/.claude/hooks/hq-domain.sh" --required | grep -q '"deny"' || fail "domain hook missed outside read"
if OPENHQ_DOMAIN=personal "$py" "$SB/.claude/skills/openhq-retro/scripts/scope.py" domains > "$SB/err.txt" 2>&1; then fail "retro accepted foreign domain"; fi
grep -q 'domain mismatch' "$SB/err.txt" || fail "unexpected retro refusal"
if HS_BANK=personal "$py" "$SB/.claude/openhq/hindsight/rebuild.py" --dry-run > "$SB/err.txt" 2>&1; then fail "foreign recall bank accepted"; fi
grep -q 'configuration override' "$SB/err.txt" || fail "unexpected recall refusal"
mv "$SB/before-pin" "$SB/openhq/policy.toml"
rm -f "$SB/err.txt"

step "5. reinstall (idempotent; an edited user file is kept, the new template goes to .kit-new)"
echo "# my note" >> "$SB/openhq/CLAUDE.md"
sh "$kit/install.sh" | tail -3
[ -e "$SB/openhq/CLAUDE.md.kit-new" ] && fail "unchanged template produced .kit-new" || true
grep -q "# my note" "$SB/openhq/CLAUDE.md" || fail "user edit lost"

echo '   "Bash(my-own-rule:*)",' > /dev/null
"$py" - "$SB/.claude/openhq/agent-deny.json" <<'PY'
import json, sys
p = sys.argv[1]; d = json.load(open(p)); d["permissions"]["deny"].append("Bash(my-own-rule:*)")
open(p, "w").write(json.dumps(d, indent=1) + "\n")
PY
echo "edited a kit file after install: ~/.claude/openhq/agent-deny.json"

step "6. uninstall"
sh "$kit/install.sh" --uninstall --purge-state | tail -6
grep -q advisorModel "$SB/.claude/settings.json" && fail "advisorModel left behind" || true
grep -q 'git-guard\|cleanupPeriodDays\|task-recall\|hook-task-precompact' "$SB/.claude/settings.json" && fail "git guard, task hooks or retention left behind" || true
[ "$(cat "$SB/.claude/settings.json")" = '{"model": "opus"}' ] || { cat "$SB/.claude/settings.json"; fail "settings.json not restored byte for byte"; }
echo "~/.claude/settings.json is back to {\"model\": \"opus\"}; ~/.claude/CLAUDE.md removed (it was not there before)"
[ -e "$SB/.claude/CLAUDE.md" ] && fail "CLAUDE.md left (it did not exist before)" || true
echo "the advisor line and all 5 integration lines gone with it"

grep -qx work "$SB/.config/openhq/domain" || fail "operator domain pin lost"
rm -f "$SB/.config/openhq/domain"
step "7. what is left"
# not ours: the fake orca (bin), the test project (Dev), the answers file, the test log, the settings.json that was
# there before, the home's git history (kept while your files are in it), and caches other tools on PATH wrote
left=$(cd "$SB" && find . -type f ! -path './bin/*' ! -path './Dev/*' ! -name answers.toml ! -name t.log \
  ! -path './.claude/settings.json' ! -path './openhq/.git/*' ! -path './.cache/*' ! -path './.local/state/gh/*' | sort)
echo "${left:-(nothing)}"
expect="./.claude/openhq/agent-deny.json
./openhq/CLAUDE.md
./openhq/policy.toml"
[ "$left" = "$expect" ] || fail "unexpected leftovers (only your edited files should stay)"
grep -q my-own-rule "$SB/.claude/openhq/agent-deny.json" || fail "edited kit file lost"

step "8. --update from a clone (a new upstream commit, then update)"
if [ -n "$(git -C "$kit" rev-parse HEAD 2>/dev/null)" ]; then
  rm -rf "$SB/.claude" "$SB/openhq" "$SB/.config/openhq"
  git clone -q "$kit" "$SB/up" && git clone -q "$SB/up" "$SB/kc"
  sh "$SB/kc/install.sh" | tail -1
  printf '\n- sandbox: a test entry\n' >> "$SB/up/CHANGELOG.md"
  git -C "$SB/up" add -A && git -C "$SB/up" -c user.name=OpenHQ -c user.email=openhq@localhost -c commit.gpgsign=false commit -qm "test release" --no-verify
  sh "$SB/kc/install.sh" --update --dry-run | tail -4
  [ "$(git -C "$SB/kc" rev-parse HEAD)" != "$(git -C "$SB/up" rev-parse HEAD)" ] || fail "--dry-run pulled"
  sh "$SB/kc/install.sh" --update | tail -4
  [ "$(git -C "$SB/kc" rev-parse HEAD)" = "$(git -C "$SB/up" rev-parse HEAD)" ] || fail "--update did not pull"
  sh "$SB/kc/install.sh" --uninstall --purge-state | tail -1
else
  echo "(skipped: the kit is not a git checkout with a commit)"
fi
HOME=$real_home
echo
echo "SANDBOX PASSED"
