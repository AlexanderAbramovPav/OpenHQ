#!/usr/bin/env python3
"""OpenHQ setup wizard, the engine behind /openhq-setup. Works without Claude too (an answers file).

usage: setup.py check                                   prerequisites and optional tools, as JSON (exit 1 when a
                                                        required one is missing)
       setup.py apply --answers answers.toml [--dry-run] write policy.toml, retro domains, advisor, integrations,
                                                        Orca repos
       setup.py add-project --path DIR [--name N] [--kind notes] [--autonomy approve] [--merge-own] [--no-register]
                                                        [--dry-run]
       setup.py propose --path DIR [--path DIR ...]     the kind each project looks like, and its rule packs (JSON)
       setup.py show                                    the current settings the wizard manages

The answers file (every table optional; see answers.example.toml next to the kit's README):

    [owner]      language = "en", retro_day = "fri", retro_time = "16:00"
    [defaults]   autonomy = "approve"            # full | approve | brief, for repos without their own table
    [[projects]] name = "web", path = "~/Dev/web", autonomy = "full", merge_own = false
                 kind = "code"                   # code | research | design | notes | personal: its rule packs
                                                 # also packs, rules_off, rules_on (references/rules.md)
    [rules]      packs_off = [], off = [], on = []   # the same switches for the whole HQ
    [github]     enabled = true, qa_team = "org/team", post_reviews = false
    [advisor]    enable = false, model = "opus"  # yes: ~/.claude/settings.json advisorModel + the advisor rule
    [integrations] deja, hindsight, firecrawl, context_mode, browser_qa = true | false
                                                 # yes + detected: the tool's rule imported in CLAUDE.md
    [automations] auto_cleanup = false, off = ["pulse"]   # schedule names to turn off
    [claude]     keep_transcripts_days = 36500   # ~/.claude/settings.json cleanupPeriodDays (365 or more; default 30)
    [hooks]      git_guard = true | false        # the optional global git guard (~/.claude/settings.json PreToolUse)
                 task_recall = true | false      # global SessionStart/PreCompact hooks: task agents keep their
                                                 # brief and HQ's relays across a compaction
    [orca]       register_home = true, register_projects = true

Every file it changes outside the HQ home is backed up first (`<file>.bak-openhq-<time>`) and recorded in the
kit's manifest, so `install.sh --uninstall` reverts it.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

if sys.version_info < (3, 11) and not os.environ.get("OPENHQ_REEXEC"):
    # macOS ships 3.9 as python3; tomllib needs 3.11+. Re-run once under the Python install.sh recorded, else the
    # newest one on PATH; each candidate is probed first, and OPENHQ_REEXEC stops a second hop.
    _cands = []
    _f = os.path.expanduser("~/.config/openhq/python")
    if os.path.isfile(_f):
        _cands.append(open(_f).read().strip())
    _cands += [shutil.which(n) for n in ("python3.14", "python3.13", "python3.12", "python3.11")]
    for _c in filter(None, _cands):
        if not os.access(_c, os.X_OK) or os.path.realpath(_c) == os.path.realpath(sys.executable):
            continue
        try:
            _ok = subprocess.run([_c, "-c", "import sys; sys.exit(sys.version_info < (3, 11))"],
                                 capture_output=True, timeout=10).returncode == 0
        except (OSError, subprocess.SubprocessError):
            _ok = False
        if _ok:
            os.environ["OPENHQ_REEXEC"] = "1"
            os.execv(_c, [_c, os.path.abspath(__file__), *sys.argv[1:]])
if sys.version_info < (3, 11):
    sys.exit("setup.py needs Python 3.11 or newer: `brew install python`, then rerun install.sh")

import tomllib  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "openhq" / "scripts"))  # the skill next to this one
import hq_rules  # noqa: E402

CONFIG = Path(os.environ.get("OPENHQ_CONFIG") or Path.home() / ".config" / "openhq")
KIT_CLAUDE = Path.home() / ".claude"  # where install.sh puts the skills, hooks and advisor.md
CLAUDE = Path(os.environ.get("CLAUDE_CONFIG_DIR") or KIT_CLAUDE).expanduser()  # the profile this Claude Code reads
ORCA = os.environ.get("ORCA_CLI_COMMAND", "orca")
BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
AUTONOMY = ("full", "approve", "brief")
PROJECT_KEYS = ("merge_own", "deploy_branch", "brief", "agent_bypass", "domain", "kind", *hq_rules.PROJECT_LISTS)
CODE_FILES = ("package.json", "pyproject.toml", "setup.py", "requirements.txt", "go.mod", "Cargo.toml", "Gemfile",
              "composer.json", "pom.xml", "build.gradle", "build.gradle.kts", "Package.swift", "CMakeLists.txt",
              "Makefile", "Dockerfile")
CODE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".rb", ".php", ".java", ".kt", ".swift", ".c", ".cc",
                 ".cpp", ".cs", ".sh", ".vue", ".svelte", ".dart", ".ex", ".scala"}
NOTE_SUFFIXES = {".md", ".markdown", ".txt", ".org", ".rst", ".docx", ".pdf", ".canvas"}
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
SCHEDULES = ("morning-brief", "retro-reminder", "cleanup", "github-sweep", "idle-prs", "monitor", "weekly-drift", "pulse")
# Oldest versions the kit was checked against: the project-lead brief needs Orca's `worker-start --spec-file`
# (1.4.251); HQ's Stop hook uses `asyncRewake` and the wizard `advisorModel` (present in Claude Code 2.1.312).
MIN_ORCA, MIN_CLAUDE = "1.4.251", "2.1.312"
TRANSCRIPTS_MIN_D = 365  # Claude Code deletes transcripts after cleanupPeriodDays (default 30): retro and deja need more
GIT_GUARD_CMD = 'bash "$HOME/.claude/hooks/git-guard.sh"'
HQ_CMD = 'python3 "$HOME/.claude/skills/openhq/scripts/hq.py"'
TASK_HOOKS = [("SessionStart", "compact|resume", f"{HQ_CMD} task-recall 2>/dev/null || true", 10),
              ("PreCompact", "manual|auto", f"{HQ_CMD} hook-task-precompact 2>/dev/null || true", 5)]


def version_tuple(text: str) -> tuple[int, ...] | None:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


def settings_json() -> tuple[Path, dict | None]:
    """~/.claude/settings.json of this profile and its content ({} when missing, None when not valid JSON)."""
    sf = CLAUDE / "settings.json"
    try:
        return sf, (json.loads(sf.read_text()) if sf.exists() else {})
    except ValueError:
        return sf, None
TS = time.strftime("%Y%m%d-%H%M%S")
# Optional tools with a rule: answer key -> how to detect it (commands on PATH, or a Claude Code plugin), the rule
# install.sh puts in ~/.claude/openhq/, and what it is. docs/integrations.md lists the whole stack.
INTEGRATIONS = {
    "deja": {"cmds": ("deja",), "rule": "deja.md", "what": "past sessions across agents, verbatim"},
    "hindsight": {"cmds": ("hs",), "rule": "hindsight.md",
                  "what": "a derived index over memory, decisions and session recaps"},
    "firecrawl": {"cmds": ("firecrawl",), "rule": "firecrawl.md",
                  "what": "web search and scraping, Developer and Research Index"},
    "context_mode": {"cmds": ("context-mode",), "plugin": "context-mode@", "rule": "context-mode.md",
                     "what": "keeps large tool output out of the context"},
    "browser_qa": {"cmds": ("orca", "cmux", "chrome-devtools"), "rule": "browser-qa.md",
                   "what": "check UI changes in the host's browser (Orca, cmux, or the chrome-devtools CLI)"},
}
# Other stack tools `check` reports (no rule, nothing changed): docs/integrations.md says what each one adds.
STACK_TOOLS = ("fff-mcp", "ast-index", "gitleaks", "codex", "gt", "cmux", "chrome-devtools", "gws", "ollama")


def plugin_enabled(prefix: str) -> bool:
    """A Claude Code plugin is enabled in settings.json (`enabledPlugins` key starting with `prefix`)."""
    try:
        d = json.loads((CLAUDE / "settings.json").read_text())
    except (OSError, ValueError):
        return False
    return any(k.startswith(prefix) and v for k, v in (d.get("enabledPlugins") or {}).items())


def detect(name: str) -> str | None:
    """Where an integration was found: the first command on PATH, or `plugin <name>`; None when it is missing."""
    it = INTEGRATIONS[name]
    for c in it["cmds"]:
        if path := shutil.which(c):
            return path
    if it.get("plugin") and plugin_enabled(it["plugin"]):
        return f"plugin {it['plugin'].rstrip('@')}"
    return None


def home() -> Path:
    try:
        return Path((CONFIG / "home").read_text().strip()).expanduser()
    except OSError:
        return Path(os.environ.get("OPENHQ_HOME") or Path.home() / "openhq").expanduser()


def policy_file() -> Path:
    return Path(os.environ.get("OPENHQ_POLICY") or home() / "policy.toml").expanduser()


def tilde(p) -> str:
    s, h = str(p), str(Path.home())
    return "~" + s[len(h):] if s.startswith(h) else s


# ---------------------------------------------------------------- minimal TOML editing (keeps comments)

def toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    raise TypeError(f"unsupported TOML value {v!r}")


HEADER = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")


def set_key(text: str, table: str, key: str, value) -> str:
    """Set `key = value` in [table]: replace the live line, else uncomment a commented `# key = …` example in that
    table, else insert it under the header; append the table when it is missing. Other lines stay as they are."""
    lines = text.split("\n")
    line = f"{key} = {toml_value(value)}"
    start = next((i for i, ln in enumerate(lines) if (m := HEADER.match(ln)) and m.group(1).strip() == table), None)
    if start is None:
        body = text.rstrip("\n")
        return f"{body}\n\n[{table}]\n{line}\n"
    end = next((i for i in range(start + 1, len(lines)) if HEADER.match(lines[i])), len(lines))
    live = re.compile(rf"^\s*{re.escape(key)}\s*=")
    example = re.compile(rf"^\s*#\s*{re.escape(key)}\s*=")
    for pat in (live, example):
        for i in range(start + 1, end):
            if pat.match(lines[i]):
                comment = re.search(r"\s+#\s.*$", lines[i].split("=", 1)[1])
                lines[i] = line + (comment.group(0) if comment else "")
                return "\n".join(lines)
    lines.insert(start + 1, line)
    return "\n".join(lines)


# ---------------------------------------------------------------- manifest (shared with install.py)

def manifest() -> dict:
    try:
        return json.loads((CONFIG / "install.json").read_text())
    except (OSError, ValueError):
        return {"files": {}, "dirs": [], "backups": {}, "kit_new": [], "json_edits": [], "line_edits": [], "hook_edits": []}


def save_manifest(m: dict):
    CONFIG.mkdir(parents=True, exist_ok=True)
    (CONFIG / "install.json").write_text(json.dumps(m, indent=1, ensure_ascii=False) + "\n")


def backup(p: Path) -> Path | None:
    if not p.exists():
        return None
    bak, n = p.with_name(f"{p.name}.bak-openhq-{TS}"), 1
    while bak.exists():  # several edits of one file in one run: each keeps its own before-state
        n += 1
        bak = p.with_name(f"{p.name}.bak-openhq-{TS}-{n}")
    shutil.copy2(p, bak)
    return bak


# ---------------------------------------------------------------- check

def run(cmd: list[str], timeout=10) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def check() -> dict:
    out = {"python": {"ok": sys.version_info >= (3, 11), "version": sys.version.split()[0], "need": "3.11+"}}
    for tool, args, need in ((ORCA, ["status", "--json"], "the Orca app (orca CLI on PATH), running"),
                             ("claude", ["--version"], "Claude Code"),
                             ("git", ["--version"], "git"),
                             ("gh", ["auth", "status"], "optional: GitHub CLI, logged in (`gh auth login`)")):
        path = shutil.which(tool)
        if not path:
            out[tool] = {"ok": False, "need": need}
            continue
        code, text = run([path, *args])
        ok = code == 0
        if tool == ORCA and ok:  # `orca status` exits 0 while the app is closed: read `app.running`
            try:
                st = json.loads(text)
                app = (st.get("result") or st).get("app") or {}
                ok = app.get("running") is True
            except (ValueError, AttributeError):
                ok = False
            if not ok:
                need = "start the Orca app (`orca status` says it is not running)"
        out[tool] = {"ok": ok, "path": path, "detail": text.splitlines()[0][:120] if text else "",
                     **({} if ok else {"need": need})}
    for tool, low in ((ORCA, MIN_ORCA), ("claude", MIN_CLAUDE)):  # too old: a warning, not a stop
        if out[tool].get("path"):
            v = version_tuple(run([out[tool]["path"], "--version"])[1])
            out[tool]["version"] = ".".join(map(str, v)) if v else None
            if v and v < version_tuple(low):
                out[tool]["warn"] = (f"version {out[tool]['version']} is older than {low}, the oldest the kit was "
                                     "checked with: update it (project leads and HQ's watch need the newer features)")
    if ORCA != "orca":
        out["orca"] = out.pop(ORCA)
    _, sj = settings_json()
    days = (sj or {}).get("cleanupPeriodDays")
    out["transcripts"] = {"ok": isinstance(days, int) and days >= TRANSCRIPTS_MIN_D, "optional": True,
                          "cleanupPeriodDays": days,
                          **({} if isinstance(days, int) and days >= TRANSCRIPTS_MIN_D else {"need": (
                              f"optional: Claude Code deletes transcripts after {days or 30} days; the retro and deja "
                              f"read them. The wizard can set cleanupPeriodDays to {TRANSCRIPTS_MIN_D} or more")})}
    out["git_guard"] = {"ok": git_guard_on(sj or {}), "optional": True,
                        "what": "global hook: no commit with conflict markers or skipped pre-commit hooks"}
    out["task_recall"] = {"ok": task_hooks_on(sj or {}), "optional": True,
                          "what": "global hooks: a task agent HQ started gets its brief, HQ's relays and the "
                                  "HQ-RESULT contract back after a compaction or resume"}
    for name, it in INTEGRATIONS.items():  # detected only: `hs` may start a server, so nothing else is run
        path = detect(name)
        want = " or ".join(f"`{c}`" for c in it["cmds"]) + (f" (or the {it['plugin'].rstrip('@')} plugin)"
                                                           if it.get("plugin") else "")
        out[name] = {"ok": bool(path), "optional": True, "what": it["what"],
                     **({"path": path} if path else {"need": f"optional: {want} on PATH (docs/integrations.md says where "
                                                             "to get it)"})}
        if path and name == "deja":
            code, text = run([path, "--version"])
            out[name]["detail"] = text.splitlines()[0][:80] if code == 0 and text else ""
    out["stack"] = {t: bool(shutil.which(t)) for t in STACK_TOOLS}  # report only (docs/integrations.md)
    out["installed"] = {"ok": (CONFIG / "install.json").exists(), "home": tilde(home()),
                        **({} if (CONFIG / "install.json").exists() else {"need": "run ./install.sh first"})}
    if CLAUDE.resolve() != KIT_CLAUDE.resolve():
        missing = [n for n in ("openhq", "openhq-retro", "openhq-setup") if not (CLAUDE / "skills" / n).exists()]
        out["profile"] = {"ok": True, "dir": tilde(CLAUDE), "note": (
            f"CLAUDE_CONFIG_DIR is {tilde(CLAUDE)}: the advisor setting goes there. The skills are in ~/.claude/skills"
            + (f"; this profile does not see {', '.join(missing)}: link them, e.g. "
               f"`ln -s ~/.claude/skills/openhq {tilde(CLAUDE)}/skills/`" if missing else ""))}
    required = ("python", "orca", "claude", "git", "installed")
    out["ready"] = all(out[k]["ok"] for k in required)
    return out


# ---------------------------------------------------------------- apply

def validate(ans: dict) -> list[str]:
    errs = []
    o = ans.get("owner") or {}
    if o.get("language", "en") != "en":
        errs.append("owner.language: en only")
    if str(o.get("retro_day", "fri")).lower()[:3] not in DAYS:
        errs.append("owner.retro_day: mon..sun")
    if not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", str(o.get("retro_time", "16:00"))):
        errs.append("owner.retro_time: HH:MM, 00:00-23:59")
    if (ans.get("defaults") or {}).get("autonomy", "approve") not in AUTONOMY:
        errs.append(f"defaults.autonomy: one of {', '.join(AUTONOMY)}")
    for i, p in enumerate(ans.get("projects") or []):
        if not isinstance(p, dict) or not (p.get("name") or p.get("path")):
            errs.append(f"projects[{i}]: needs name or path")
            continue
        if p.get("autonomy", "approve") not in AUTONOMY:
            errs.append(f"projects[{i}].autonomy: one of {', '.join(AUTONOMY)}")
        for k in ("merge_own", "agent_bypass"):
            if k in p and not isinstance(p[k], bool):
                errs.append(f"projects[{i}].{k}: true or false, not {p[k]!r}")
    errs += hq_rules.problems(rules_part(ans))
    for table, key in (("github", "enabled"), ("github", "post_reviews"), ("advisor", "enable"),
                       ("automations", "auto_cleanup"), ("orca", "register_home"), ("orca", "register_projects"),
                       *(("integrations", n) for n in INTEGRATIONS)):
        v = (ans.get(table) or {}).get(key)
        if v is not None and not isinstance(v, bool):
            errs.append(f"{table}.{key}: true or false (no quotes), not {v!r}")
    kd = (ans.get("claude") or {}).get("keep_transcripts_days")
    if kd is not None and (isinstance(kd, bool) or not isinstance(kd, int) or kd < TRANSCRIPTS_MIN_D):
        errs.append(f"claude.keep_transcripts_days: a whole number of days, {TRANSCRIPTS_MIN_D} or more (never 0: "
                    "that turns transcripts off), not {kd!r}".replace("{kd!r}", repr(kd)))
    for key in ("git_guard", "task_recall"):
        v = (ans.get("hooks") or {}).get(key)
        if v is not None and not isinstance(v, bool):
            errs.append(f"hooks.{key}: true or false (no quotes), not {v!r}")
    unknown = [k for k in ans.get("integrations") or {} if k not in INTEGRATIONS]
    if unknown:
        errs.append(f"integrations: unknown {unknown}; known: {', '.join(INTEGRATIONS)}")
    bad = [s for s in (ans.get("automations") or {}).get("off") or [] if s not in SCHEDULES]
    if bad:
        errs.append(f"automations.off: unknown {bad}; known: {', '.join(SCHEDULES)}")
    return errs


def rules_part(ans: dict) -> dict:
    """The rule switches of the answers, in policy.toml's shape."""
    return {"rules": ans.get("rules") or {},
            "repo": {project_name(p): {k: p[k] for k in ("kind", *hq_rules.PROJECT_LISTS) if k in p}
                     for p in ans.get("projects") or [] if isinstance(p, dict) and (p.get("name") or p.get("path"))}}


def propose_kind(path: Path) -> tuple[str, str]:
    """(kind, why) from the project's files: a first guess for the owner to confirm, never applied on its own."""
    names = [n for n in CODE_FILES if (path / n).is_file()]
    if names:
        return "code", f"it has {names[0]}"
    code = notes = seen = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "node_modules"]
        for f in files:
            seen += 1
            suffix = Path(f).suffix.lower()
            code += suffix in CODE_SUFFIXES
            notes += suffix in NOTE_SUFFIXES
        if seen > 5000:
            break
    if notes > code:
        return "notes", f"{notes} text files, {code} code files"
    return "code", f"{code} code files, {notes} text files"


def propose(paths: list[str]) -> list[dict]:
    out = []
    for p in paths:
        path = Path(p).expanduser().resolve()
        if not path.is_dir():
            raise SystemExit(f"{tilde(path)} is not a folder")
        kind, why = propose_kind(path)
        out.append({"name": path.name, "path": str(path), "kind": kind, "why": why, "packs": hq_rules.kinds()[kind]})
    return out


def project_name(p: dict) -> str:
    return p.get("name") or Path(p["path"]).expanduser().name


def toml_key(k: str) -> str:
    """A TOML key as it must be written: a dotted or spaced repo name (`my.app`) is quoted."""
    return k if BARE_KEY.fullmatch(k) else json.dumps(k, ensure_ascii=False)


def integrations_effective(ans: dict) -> dict[str, bool]:
    """Each answered integration as policy.toml records it: on only when the answer is yes and the command is on
    PATH (a yes for a missing tool is recorded as off, and said)."""
    return {n: v is True and bool(detect(n)) for n, v in (ans.get("integrations") or {}).items() if n in INTEGRATIONS}


def policy_text(text: str, ans: dict, integ: dict | None = None) -> str:
    o = ans.get("owner") or {}
    for k in ("language", "retro_day", "retro_time"):
        if k in o:
            v = str(o[k]).lower()[:3] if k == "retro_day" else o[k]
            text = set_key(text, "owner", k, v)
    if "autonomy" in (ans.get("defaults") or {}):
        text = set_key(text, "default", "autonomy", ans["defaults"]["autonomy"])
    for p in ans.get("projects") or []:
        t = f"repo.{toml_key(project_name(p))}"
        text = set_key(text, t, "autonomy", p.get("autonomy", "approve"))
        for k in PROJECT_KEYS:
            if k in p:
                text = set_key(text, t, k, p[k])
    for k in hq_rules.HQ_LISTS:
        if k in (ans.get("rules") or {}):
            text = set_key(text, "rules", k, ans["rules"][k])
    gh = ans.get("github") or {}
    text = set_key(text, "adapters", "github", gh.get("enabled") is True)  # explicit: off unless the answer is yes
    for k in ("qa_team", "post_reviews", "review_skill"):
        if gh.get(k) not in (None, ""):
            text = set_key(text, "github", k, gh[k])
    adv = ans.get("advisor") or {}
    if "enable" in adv:
        text = set_key(text, "advisor", "enabled", bool(adv["enable"]))
    au = ans.get("automations") or {}
    if "auto_cleanup" in au:
        text = set_key(text, "auto_cleanup", "enabled", bool(au["auto_cleanup"]))
    for name in au.get("off") or []:
        text = set_key(text, f"schedules.{name}", "enabled", False)
    for name, on in (integ or {}).items():
        text = set_key(text, "integrations", name, on)
    return text


def policy_mismatch(pol: dict, ans: dict, integ: dict | None = None) -> list[str]:
    """Each answer, read back from the parsed policy: what differs (a wrong type, a key under the wrong table)."""
    out = []

    def want(path: list[str], value):
        cur = pol
        for k in path:
            cur = cur.get(k) if isinstance(cur, dict) else None
        if cur != value:
            out.append(f"{'.'.join(path)} is {cur!r}, not {value!r}")
    o = ans.get("owner") or {}
    for k in ("language", "retro_time"):
        if k in o:
            want(["owner", k], o[k])
    if "retro_day" in o:
        want(["owner", "retro_day"], str(o["retro_day"]).lower()[:3])
    if "autonomy" in (ans.get("defaults") or {}):
        want(["default", "autonomy"], ans["defaults"]["autonomy"])
    for p in ans.get("projects") or []:
        name = project_name(p)
        want(["repo", name, "autonomy"], p.get("autonomy", "approve"))
        for k in PROJECT_KEYS:
            if k in p:
                want(["repo", name, k], p[k])
    for k in hq_rules.HQ_LISTS:
        if k in (ans.get("rules") or {}):
            want(["rules", k], ans["rules"][k])
    want(["adapters", "github"], (ans.get("github") or {}).get("enabled") is True)
    au = ans.get("automations") or {}
    if "auto_cleanup" in au:
        want(["auto_cleanup", "enabled"], bool(au["auto_cleanup"]))
    for name in au.get("off") or []:
        want(["schedules", name, "enabled"], False)
    for name, on in (integ or {}).items():
        want(["integrations", name], on)
    return out


def gh_problem() -> str | None:
    """Why the GitHub adapter would not work here, or None."""
    if not shutil.which("gh"):
        return "not installed (brew install gh)"
    return None if run(["gh", "auth", "status"])[0] == 0 else "not logged in (gh auth login)"


def retro_domains(ans: dict) -> str:
    lines = ["# Retro domains (written by /openhq-setup): one retro pass per domain; `scope.py domains` shows them.",
             "[domains.hq]", f"paths = {toml_value([tilde(home())])}"]
    paths = [tilde(Path(p["path"]).expanduser()) for p in ans.get("projects") or [] if p.get("path")]
    if paths:
        lines += ["", "[domains.projects]", f"paths = {toml_value(paths)}"]
    lines += ["", "[domains.other]", 'paths = ["*"]', ""]
    return "\n".join(lines)


def apply(ans: dict, dry: bool) -> list[str]:
    errs = validate(ans)
    if errs:
        raise SystemExit("answers: " + "; ".join(errs))
    log: list[str] = []
    pf = policy_file()
    if not pf.exists():
        raise SystemExit(f"{tilde(pf)} is missing: run ./install.sh first")
    old = pf.read_text()
    integ = integrations_effective(ans)
    new = policy_text(old, ans, integ)
    pin = CONFIG / "domain"
    if pin.exists():
        domain = pin.read_text().strip()
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", domain):
            raise SystemExit("invalid domain pin")
        new = set_key(new, "isolation", "domain", domain)
        new = set_key(new, f"repo.{toml_key(home().name)}", "domain", domain)
        if any(repo.get("domain") != domain for repo in tomllib.loads(new).get("repo", {}).values()):
            raise SystemExit("every project must have the pinned domain")
        for project in ans.get("projects", []):
            if project.get("path") and not Path(project["path"]).expanduser().resolve().is_relative_to(Path.home().resolve()):
                raise SystemExit("project outside the domain home")
    elif any("domain" in project for project in ans.get("projects", [])):
        raise SystemExit("set the domain pin before assigning project domains")
    problems = policy_mismatch(tomllib.loads(new), ans, integ)  # never write a policy the engine reads differently
    if problems:
        raise SystemExit("policy.toml would not say what the answers say: " + "; ".join(problems))
    if new != old:
        log.append(f"~ {tilde(pf)}: " + ", ".join(sorted(changed_tables(old, new))))
        if not dry:
            pf.write_text(new)
    log += [f"! rules: {n}" for n in hq_rules.all_notices(tomllib.loads(new), home())]
    rd = CONFIG / "retro.toml"
    text = retro_domains(ans)
    if (rd.read_text() if rd.exists() else None) != text:
        log.append(f"~ {tilde(rd)}: retro domains")
        if not dry:
            CONFIG.mkdir(parents=True, exist_ok=True)
            rd.write_text(text)
    if (ans.get("github") or {}).get("enabled") is True and (why := gh_problem()):
        log.append(f"! GitHub is on but `gh` is {why}: HQ reports the GitHub source as blind until it works")
    adv = ans.get("advisor") or {}
    if adv.get("enable"):
        log += advisor_on(str(adv.get("model") or "opus"), dry)
    elif adv.get("enable") is False:
        log += advisor_off(dry)
    for name, want_on in (ans.get("integrations") or {}).items():
        rule, cmd = INTEGRATIONS[name]["rule"], INTEGRATIONS[name]["cmds"][0]
        if want_on and not integ[name]:
            log.append(f"! {name}: `{cmd}` is not on PATH, so it stays off (docs/integrations.md says where to get it; "
                       "rerun the wizard after you install it)")
        log += rule_on(rule, dry) if integ[name] else rule_off(rule, dry)
    if kd := (ans.get("claude") or {}).get("keep_transcripts_days"):
        log += settings_key_on("cleanupPeriodDays", kd, dry)
    gg = (ans.get("hooks") or {}).get("git_guard")
    if gg is not None:
        log += git_guard_set(gg, dry)
    tr = (ans.get("hooks") or {}).get("task_recall")
    if tr is not None:
        log += task_hooks_set(tr, dry)
    orca = ans.get("orca") or {}
    if orca.get("register_home", False):
        log.append(orca_add(home(), dry))
    if orca.get("register_projects", False):
        for p in ans.get("projects") or []:
            if p.get("path"):
                log.append(orca_add(Path(p["path"]).expanduser(), dry))
    if not dry:
        (CONFIG / "answers.toml").write_text(answers_toml(ans))
    return log or ["= nothing to change"]


def changed_tables(old: str, new: str) -> set[str]:
    a, b = tomllib.loads(old), tomllib.loads(new)
    out = set()
    for k in set(a) | set(b):
        if a.get(k) != b.get(k):
            if isinstance(b.get(k), dict) and isinstance(a.get(k) or {}, dict):
                sub = {s for s in set(a.get(k) or {}) | set(b.get(k) or {}) if (a.get(k) or {}).get(s) != b[k].get(s)}
                out |= {f"[{k}.{s}]" if isinstance(b[k].get(s), dict) else f"[{k}] {s}" for s in sub}
            else:
                out.add(f"[{k}]")
    return out


def advisor_on(model: str, dry: bool) -> list[str]:
    """~/.claude/settings.json advisorModel + the advisor rule imported from ~/.claude/CLAUDE.md (backed up, recorded
    in the manifest so uninstall reverts both)."""
    log, m = [], manifest()
    sf = CLAUDE / "settings.json"
    try:
        d = json.loads(sf.read_text()) if sf.exists() else {}
    except ValueError:
        return [f"! {tilde(sf)} is not valid JSON: advisor not set (fix the file, then rerun)"]
    if d.get("advisorModel") != model:
        edit = {"file": str(sf), "key": "advisorModel", "new": model, **({"old": d["advisorModel"]} if "advisorModel" in d else {})}
        log.append(f"~ {tilde(sf)}: advisorModel = {model}" + (f" (was {d['advisorModel']})" if "advisorModel" in d else ""))
        if not dry:
            bak = backup(sf)
            sf.parent.mkdir(parents=True, exist_ok=True)
            sf.write_text(json.dumps({**d, "advisorModel": model}, indent=2, ensure_ascii=False) + "\n")
            m["json_edits"].append({**edit, "backup": str(bak) if bak else None, "at": time.time()})
    rule = KIT_CLAUDE / "openhq" / "advisor.md"
    cm = CLAUDE / "CLAUDE.md"
    line = ADVISOR_LINE
    text = cm.read_text() if cm.exists() else ""
    if rule.exists() and line not in text.splitlines():
        log.append(f"~ {tilde(cm)}: + {line}")
        if not dry:
            bak = backup(cm)
            cm.write_text(text + ("" if not text or text.endswith("\n") else "\n") + line + "\n")
            m["line_edits"].append({"file": str(cm), "line": line, "existed": bool(text), "backup": str(bak) if bak else None})
    elif not rule.exists():
        log.append(f"! {tilde(rule)} is missing: run ./install.sh first")
    if not dry and log:
        save_manifest(m)
    return log


ADVISOR_LINE = "@~/.claude/openhq/advisor.md"  # absolute: resolves from any Claude profile dir


def settings_key_on(key: str, value, dry: bool) -> list[str]:
    """One top-level key in ~/.claude/settings.json (backed up, recorded in json_edits: uninstall puts the old value
    back while the key still holds the kit's value)."""
    sf, d = settings_json()
    if d is None:
        return [f"! {tilde(sf)} is not valid JSON: {key} not set (fix the file, then rerun)"]
    if d.get(key) == value:
        return []
    log = [f"~ {tilde(sf)}: {key} = {value}" + (f" (was {d[key]})" if key in d else "")]
    if not dry:
        m = manifest()
        bak = backup(sf)
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps({**d, key: value}, indent=2, ensure_ascii=False) + "\n")
        m["json_edits"].append({"file": str(sf), "key": key, "new": value, **({"old": d[key]} if key in d else {}),
                                "backup": str(bak) if bak else None, "at": time.time()})
        save_manifest(m)
    return log


def hook_on(d: dict, event: str, command: str) -> bool:
    return any(h.get("command") == command for m in (d.get("hooks") or {}).get(event) or []
               if isinstance(m, dict) for h in m.get("hooks") or [] if isinstance(h, dict))


def git_guard_on(d: dict) -> bool:
    return hook_on(d, "PreToolUse", GIT_GUARD_CMD)


def task_hooks_on(d: dict) -> bool:
    return all(hook_on(d, ev, cmd) for ev, _, cmd, _ in TASK_HOOKS)


def global_hooks_set(entries: list[tuple[str, str, str, int]], want: bool, dry: bool, what: str) -> list[str]:
    """Add or remove kit hook entries (event, matcher, command, timeout) in ~/.claude/settings.json. Each add is
    recorded in the manifest's hook_edits, so `install.sh --uninstall` and a later "no" take out exactly those entries
    and leave every other hook as it is."""
    sf, d = settings_json()
    if d is None:
        return [f"! {tilde(sf)} is not valid JSON: {what} not changed (fix the file, then rerun)"]
    todo = [e for e in entries if hook_on(d, e[0], e[2]) != want]
    if not todo:
        return []
    hooks = dict(d.get("hooks") or {})
    for event, matcher, command, timeout in todo:
        ms = [m for m in hooks.get(event) or []]
        if want:
            ms.append({"matcher": matcher, "hooks": [{"type": "command", "command": command, "timeout": timeout}]})
        else:
            ms = [{**m, "hooks": [h for h in m.get("hooks") or [] if h.get("command") != command]}
                  for m in ms if isinstance(m, dict)]
            ms = [m for m in ms if m.get("hooks")]
        if ms:
            hooks[event] = ms
        else:
            hooks.pop(event, None)
    new = {**d, "hooks": hooks} if hooks else {k: v for k, v in d.items() if k != "hooks"}
    log = [f"~ {tilde(sf)}: {'+' if want else '-'} {event}({matcher}) {what}" for event, matcher, _, _ in todo]
    if not dry:
        m = manifest()
        bak = backup(sf)
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps(new, indent=2, ensure_ascii=False) + "\n")
        cmds = {e[2] for e in todo}
        edits = [e for e in m.get("hook_edits") or [] if e.get("command") not in cmds]
        if want:
            edits += [{"file": str(sf), "event": event, "matcher": matcher, "command": command,
                       "backup": str(bak) if bak else None, "at": time.time()}
                      for event, matcher, command, _ in todo]
        m["hook_edits"] = edits
        save_manifest(m)
    return log


def git_guard_set(want: bool, dry: bool) -> list[str]:
    """The kit's git guard: ~/.claude/settings.json `hooks.PreToolUse` (matcher Bash)."""
    if want and not (KIT_CLAUDE / "hooks" / "git-guard.sh").exists():
        return ["! ~/.claude/hooks/git-guard.sh is missing: run ./install.sh first"]
    return global_hooks_set([("PreToolUse", "Bash", GIT_GUARD_CMD, 15)], want, dry, "git-guard.sh")


def task_hooks_set(want: bool, dry: bool) -> list[str]:
    """The task agents' compaction hooks: SessionStart compact|resume `task-recall` and PreCompact
    `hook-task-precompact`, global because a task agent runs in its own worktree, never in the HQ home."""
    return global_hooks_set(TASK_HOOKS, want, dry, "openhq task hook")


def rule_line(rule: str) -> str:
    return f"@~/.claude/openhq/{rule}"


def rule_on(rule: str, dry: bool) -> list[str]:
    """Import one kit rule (~/.claude/openhq/<rule>) from CLAUDE.md: backed up first, recorded in the manifest so
    `install.sh --uninstall` and a later "no" both take it out again. A line already there (yours) is left alone."""
    src, cm, line = KIT_CLAUDE / "openhq" / rule, CLAUDE / "CLAUDE.md", rule_line(rule)
    if not src.exists():
        return [f"! {tilde(src)} is missing: run ./install.sh first"]
    text = cm.read_text() if cm.exists() else ""
    if line in text.splitlines():
        return []
    if dry:
        return [f"~ {tilde(cm)}: + {line}"]
    m = manifest()
    bak = backup(cm)
    cm.parent.mkdir(parents=True, exist_ok=True)
    cm.write_text(text + ("" if not text or text.endswith("\n") else "\n") + line + "\n")
    m["line_edits"].append({"file": str(cm), "line": line, "existed": bool(text), "backup": str(bak) if bak else None})
    save_manifest(m)
    return [f"~ {tilde(cm)}: + {line}"]


def rule_off(rule: str, dry: bool) -> list[str]:
    """Take out an import line the kit added (the manifest says so); a line you wrote yourself stays."""
    line, m, log, keep = rule_line(rule), manifest(), [], []
    for e in m.get("line_edits") or []:
        if e.get("line") != line:
            keep.append(e)
            continue
        cm = Path(e["file"])
        text = cm.read_text() if cm.exists() else ""
        if line not in text.splitlines():
            continue  # already gone
        log.append(f"~ {tilde(cm)}: - {line}")
        if not dry:
            backup(cm)
            cm.write_text("\n".join(ln for ln in text.split("\n") if ln != line))
    if log and not dry:
        m["line_edits"] = keep
        save_manifest(m)
    return log


def advisor_off(dry: bool) -> list[str]:
    """Undo what advisor_on wrote (an answer went from yes to no): advisorModel back to its old value, the import
    line out of CLAUDE.md. Only the kit's own edits, as the manifest records them; a value the user set stays."""
    log, m = [], manifest()
    keep_json, keep_lines = [], []
    for e in m.get("json_edits") or []:
        if e.get("key") != "advisorModel":
            keep_json.append(e)
            continue
        sf = Path(e["file"])
        try:
            d = json.loads(sf.read_text()) if sf.exists() else {}
        except ValueError:
            log.append(f"! {tilde(sf)} is not valid JSON: advisorModel left as it is")
            keep_json.append(e)
            continue
        if d.get("advisorModel") != e.get("new"):
            continue  # the user changed it since: theirs now
        d = {k: v for k, v in d.items() if k != "advisorModel"}
        if "old" in e:
            d["advisorModel"] = e["old"]
        log.append(f"~ {tilde(sf)}: advisorModel " + (f"back to {e['old']}" if "old" in e else "removed"))
        if not dry:
            backup(sf)
            sf.write_text(json.dumps(d, indent=2, ensure_ascii=False) + "\n")
    for e in m.get("line_edits") or []:
        cm = Path(e["file"])
        text = cm.read_text() if cm.exists() else ""
        if e.get("line") not in (ADVISOR_LINE, "@openhq/advisor.md"):
            keep_lines.append(e)
            continue
        if e["line"] not in text.splitlines():
            continue  # already gone
        log.append(f"~ {tilde(cm)}: - {e['line']}")
        if not dry:
            backup(cm)
            cm.write_text("\n".join(ln for ln in text.split("\n") if ln != e["line"]))
    if not dry and log:
        m["json_edits"], m["line_edits"] = keep_json, keep_lines
        save_manifest(m)
    return log


def orca_add(path: Path, dry: bool) -> str:
    orca = shutil.which(ORCA)
    path = Path(path).expanduser()
    if not orca:
        return f"! orca not on PATH: add {tilde(path)} in the Orca app (Add project)"
    if not path.exists():
        return f"! {tilde(path)} does not exist: not added to Orca"
    code, out = run([orca, "repo", "list", "--json"], timeout=15)
    if code == 0 and path.resolve() in orca_repo_paths(out):
        return f"= {tilde(path)} already in Orca"
    if dry:
        return f"+ orca repo add --path {tilde(path)}"
    code, out = run([orca, "repo", "add", "--path", str(path), "--json"], timeout=30)
    return f"+ {tilde(path)} added to Orca" if code == 0 else f"! orca repo add {tilde(path)} failed: {out[:200]}"


def orca_repo_paths(text: str) -> set[Path]:
    """The resolved paths in `orca repo list --json` (an exact match: ~/Dev/app is not ~/Dev/app-old)."""
    try:
        d = json.loads(text)
    except ValueError:
        return set()
    d = d.get("result", d) if isinstance(d, dict) else d
    repos = d.get("repos") if isinstance(d, dict) else d
    out = set()
    for r in repos if isinstance(repos, list) else []:
        p = r.get("path") if isinstance(r, dict) else None
        if p:
            out.add(Path(p).expanduser().resolve())
    return out


def answers_toml(ans: dict) -> str:
    """The answers as a file the next run can start from (`--answers ~/.config/openhq/answers.toml`)."""
    out = ["# Last /openhq-setup answers; rerun: setup.py apply --answers this-file"]
    for table, val in ans.items():
        if table == "projects":
            for p in val:
                out += ["", "[[projects]]"] + [f"{k} = {toml_value(v)}" for k, v in p.items()]
        elif isinstance(val, dict):
            out += ["", f"[{table}]"] + [f"{k} = {toml_value(v)}" for k, v in val.items()]
    return "\n".join(out) + "\n"


def add_project(a) -> list[str]:
    path = Path(a.path).expanduser().resolve()
    if not (path / ".git").exists():
        raise SystemExit(f"{tilde(path)} is not a git repository")
    p = {"name": a.name or path.name, "path": str(path), "autonomy": a.autonomy}
    if getattr(a, "domain", None):
        p["domain"] = a.domain
    if a.merge_own:
        p["merge_own"] = True
    if getattr(a, "kind", None):
        p["kind"] = a.kind
    prev = {}
    f = CONFIG / "answers.toml"
    if f.exists():
        prev = tomllib.loads(f.read_text())
    projects = [x for x in prev.get("projects") or [] if project_name(x) != p["name"]] + [p]
    ans = {k: v for k, v in prev.items() if k not in ("projects", "advisor", "orca", "integrations")}
    ans["projects"] = projects
    ans["orca"] = {"register_home": False, "register_projects": False}
    log = apply(ans, a.dry_run)
    if not a.no_register:
        log.append(orca_add(path, a.dry_run))
    if not a.dry_run:
        ans["orca"] = prev.get("orca") or {}
        for k in ("advisor", "integrations"):
            if prev.get(k):
                ans[k] = prev[k]
        (CONFIG / "answers.toml").write_text(answers_toml(ans))
    log.append(f"next: HQ starts agents there with `hq.py start --repo-id <id from orca repo list> ...`; "
               f"autonomy {a.autonomy} (policy.toml [repo.{p['name']}])")
    return log


def show() -> dict:
    pol = tomllib.loads(policy_file().read_text()) if policy_file().exists() else {}
    sf = CLAUDE / "settings.json"
    try:
        adv = json.loads(sf.read_text()).get("advisorModel") if sf.exists() else None
    except ValueError:
        adv = "(settings.json unreadable)"
    return {"home": tilde(home()), "owner": pol.get("owner"), "default": pol.get("default"),
            "repos": {k: v.get("autonomy") for k, v in (pol.get("repo") or {}).items()},
            "rules": {"hq": {k: v for k, v in (pol.get("rules") or {}).items() if k in hq_rules.HQ_LISTS},
                      "projects": {k: hq_rules.resolve(pol, home(), k)["packs"] for k in pol.get("repo") or {}}},
            "adapters": pol.get("adapters"), "github": pol.get("github"), "advisorModel": adv,
            "auto_cleanup": (pol.get("auto_cleanup") or {}).get("enabled"),
            "integrations": {n: {"policy": (pol.get("integrations") or {}).get(n), "found": detect(n)}
                             for n in INTEGRATIONS},
            "schedules_off": [k for k, v in (pol.get("schedules") or {}).items() if v.get("enabled") is False]}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="setup.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    s = sub.add_parser("apply")
    s.add_argument("--answers", required=True)
    s.add_argument("--dry-run", action="store_true")
    s = sub.add_parser("add-project")
    s.add_argument("--path", required=True)
    s.add_argument("--name")
    s.add_argument("--autonomy", choices=AUTONOMY, default="approve")
    s.add_argument("--kind", choices=tuple(hq_rules.kinds()), help="what the project is: picks its rule packs")
    s.add_argument("--domain", help="project domain in a pinned installation")
    s.add_argument("--merge-own", action="store_true")
    s.add_argument("--no-register", action="store_true", help="do not run `orca repo add`")
    s.add_argument("--dry-run", action="store_true")
    s = sub.add_parser("propose")
    s.add_argument("--path", required=True, action="append")
    sub.add_parser("show")
    a = ap.parse_args(argv)
    if a.cmd == "check":
        res = check()
        print(json.dumps(res, indent=1, ensure_ascii=False))
        sys.exit(0 if res["ready"] else 1)
    if a.cmd == "apply":
        ans = tomllib.loads(Path(a.answers).expanduser().read_text())
        for line in apply(ans, a.dry_run):
            print(("dry run: " if a.dry_run else "") + line)
    elif a.cmd == "add-project":
        for line in add_project(a):
            print(("dry run: " if a.dry_run else "") + line)
    elif a.cmd == "propose":
        print(json.dumps(propose(a.path), indent=1, ensure_ascii=False))
    else:
        print(json.dumps(show(), indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
