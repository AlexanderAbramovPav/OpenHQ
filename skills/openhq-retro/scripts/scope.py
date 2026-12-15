#!/usr/bin/env python3
"""Sessions, user messages and tool numbers for a retro, read straight from Claude Code's transcripts.

usage: scope.py sessions [--domain NAME] [--since 7d] [--exclude <id-prefix> ...]   JSON lines, newest first
       scope.py messages <transcript.jsonl> [--since 2026-11-01T00:00] [--all]       the user's messages
       scope.py stats [--domain NAME] [--since 7d]                                   tool counts, errors, denials
       scope.py domains                                                              the configured domains

Transcripts are `<claude config dir>/projects/<encoded cwd>/<session id>.jsonl` (CLAUDE_CONFIG_DIR, else ~/.claude).
A session's domain comes from the directory it was started in, so a session in a scratchpad or a worktree counts
where it began. Domains are set in ~/.config/openhq/retro.toml (the setup wizard writes it):

    [domains.hq]
    paths = ["~/openhq"]
    [domains.projects]
    paths = ["~/Dev", "~/orca/workspaces"]

Without that file there are two: `hq` (the HQ home) and `projects` (everything else). A session matches the first
domain with a path prefix that fits; a domain with `paths = ["*"]` takes the rest.

`messages` keeps messages typed while the agent was busy (Claude Code stores them as `queued_command` attachments,
not `type: user` records; `via: mid-turn`). Wakes and relays typed by HQ, task notifications and teammate messages
are dropped unless `--all`.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import runpy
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
            # the script that was run, not this file: lost.py imports scope and must re-run as itself
            os.execv(_c, [_c, os.path.abspath(sys.argv[0]), *sys.argv[1:]])

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11 and no newer one found: only the default domains
    tomllib = None

# Share HQ's file gate without importing the engine or changing sys.path.
_DOMAIN_GATE = Path(__file__).resolve().parents[2] / "openhq" / "scripts" / "hq_domain.py"
if sys.version_info >= (3, 11):
    DOMAIN = runpy.run_path(str(_DOMAIN_GATE))["activate"]()
elif "OPENHQ_DOMAIN" in os.environ or (Path.home() / ".config/openhq/domain").exists():
    sys.exit("HQ domain gate requires Python 3.11 or newer")

HOME = Path.home()
CONFIG = Path(os.environ.get("OPENHQ_CONFIG") or HOME / ".config" / "openhq")


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude").expanduser()


def encode(path: str) -> str:
    """Claude Code's project folder name for a cwd: every non-alphanumeric character becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(Path(path).expanduser()))


def hq_home() -> str:
    try:
        return (CONFIG / "home").read_text().strip() or str(HOME / "openhq")
    except OSError:
        return str(HOME / "openhq")


def domains() -> dict[str, list[str]]:
    f = CONFIG / "retro.toml"
    if tomllib and f.exists():
        d = tomllib.loads(f.read_text()).get("domains") or {}
        out = {k: list(v.get("paths") or []) for k, v in d.items()}
        if out:
            return out
    return {"hq": [hq_home()], "projects": ["*"]}


SCRATCHPAD = re.compile(r"/tmp/claude-\d+/(-[^/]+)/")


def domain_of(project_dir: str, doms: dict[str, list[str]], cwd: str = "") -> str | None:
    """The real cwd decides (a path prefix on a '/' boundary). A scratchpad cwd, or none, falls back to the encoded
    folder name, which is ambiguous ('openhq-old' reads like 'openhq/old'): good enough for a retro."""
    m = SCRATCHPAD.search(cwd or "")
    enc_dir = m.group(1) if m else project_dir
    use_cwd = bool(cwd) and not m
    rest = None
    for name, paths in doms.items():
        for p in paths:
            if p == "*":
                rest = rest or name
                continue
            full = str(Path(p).expanduser())
            if use_cwd and (cwd == full or cwd.startswith(full.rstrip("/") + "/")):
                return name
            enc = encode(p)
            if not use_cwd and (enc_dir == enc or enc_dir.startswith(enc + "-")):
                return name
    return rest


def parse_since(s: str) -> float:
    """12h, 7d, 2w or YYYY-MM-DD (the same format as hq.py), as an epoch time."""
    s = (s or "7d").strip()
    m = re.fullmatch(r"(\d+)([hdw])", s)
    if m:
        return time.time() - int(m.group(1)) * {"h": 3600, "d": 86400, "w": 604800}[m.group(2)]
    try:
        return time.mktime(time.strptime(s, "%Y-%m-%d"))
    except ValueError:
        sys.exit(f"--since: use 12h, 7d, 2w or YYYY-MM-DD, not {s!r}")


def transcripts(since: float):
    for f in (claude_dir() / "projects").glob("*/*.jsonl"):
        try:
            st = f.stat()
        except OSError:
            continue
        if st.st_mtime >= since:
            yield f, st


def records(lines):
    """The JSON objects of a JSONL stream; blank, broken and non-object lines are skipped."""
    for line in lines:
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if isinstance(o, dict):
            yield o


def head_info(path: Path) -> dict:
    """cwd, first timestamp and the first typed line (a title) from the first records of a transcript."""
    info = {"cwd": "", "started": "", "title": ""}
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for o in records(line for _, line in zip(range(200), f)):
                info["cwd"] = info["cwd"] or o.get("cwd") or ""
                info["started"] = info["started"] or o.get("timestamp") or ""
                if not info["title"] and o.get("type") == "user" and not o.get("isMeta"):
                    t = _text((o.get("message") or {}).get("content")).strip()
                    if t and not t.startswith(NOT_HUMAN):
                        info["title"] = " ".join(t.split())[:120]
                if all(info.values()):
                    break
    except OSError:
        pass
    return info


NOT_HUMAN = ("<task-notification", "<teammate-message", "Another Claude session sent", "<local-command",
             "<command-name>", "<command-message>", "Caveat:", "[Request interrupted", "[from OpenHQ]",
             "OpenHQ watch:", "[HQ brief review]", "[HQ memory probe]", "<system-reminder>")


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return ""
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def user_messages(path, since: str = "", everything: bool = False) -> list[dict]:
    """The user's messages in a Claude JSONL transcript, typed and mid-turn ones, oldest first."""
    out, absorbed = [], []
    with open(path, encoding="utf-8", errors="replace") as f:
        wanted = (ln for ln in f if '"user"' in ln or "queued_command" in ln or "queue-operation" in ln)
        for o in records(wanted):
            typ = o.get("type")
            if typ == "user" and not o.get("isMeta") and not o.get("isSidechain"):
                text = _text((o.get("message") or {}).get("content")).strip()
                if text:
                    out.append({"ts": o.get("timestamp") or "", "via": "typed", "text": text})
            elif typ == "attachment" and (o.get("attachment") or {}).get("type") == "queued_command":
                a = o["attachment"]
                human = (a.get("origin") or {}).get("kind") == "human" or a.get("humanTurn")
                text = _text(a.get("prompt")).strip()
                if text and (human or everything):
                    out.append({"ts": a.get("timestamp") or o.get("timestamp") or "", "via": "mid-turn", "text": text})
            elif typ == "queue-operation" and o.get("operation") == "remove" and o.get("reason") == "absorbed_mid_turn":
                absorbed.append({"ts": o.get("timestamp") or "", "via": "mid-turn",
                                 "text": _text(o.get("content")).strip()})
    seen = {(m["via"], m["text"]) for m in out if m["via"] == "mid-turn"}
    out += [m for m in absorbed if m["text"] and ("mid-turn", m["text"]) not in seen]
    out = [m for m in out if m["ts"] >= since and (everything or not m["text"].lstrip().startswith(NOT_HUMAN))]
    return sorted(out, key=lambda m: m["ts"])


DENIED = re.compile(r"doesn't want to proceed|was rejected|permission to use .* (?:was )?denied|"
                    r"blocked by (?:a )?hook|PreToolUse:\w+ hook error", re.I)


def session_stats(path: Path) -> dict:
    """Tool calls by name, tool errors, denied calls (user or hook), tokens and turns of one transcript."""
    tools: dict[str, int] = {}
    errors: dict[str, int] = {}
    names: dict[str, str] = {}
    tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    denied = turns = 0
    counted: set[str] = set()
    with path.open(encoding="utf-8", errors="replace") as f:
        for o in records(f):
            msg = o.get("message") if isinstance(o.get("message"), dict) else {}
            content = msg.get("content") if isinstance(msg.get("content"), list) else []
            # Claude Code writes one record per content block of a reply, each with the reply's full usage:
            # count a reply's tokens and its turn once, by message id
            mid = msg.get("id")
            if o.get("type") == "assistant" and msg and (not mid or mid not in counted):
                counted.add(mid or "")
                turns += 1
                u = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                tokens["input"] += u.get("input_tokens") or 0
                tokens["output"] += u.get("output_tokens") or 0
                tokens["cache_read"] += u.get("cache_read_input_tokens") or 0
                tokens["cache_write"] += u.get("cache_creation_input_tokens") or 0
            if o.get("type") == "assistant":
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        tools[b.get("name") or "?"] = tools.get(b.get("name") or "?", 0) + 1
                        names[b.get("id") or ""] = b.get("name") or "?"
            elif o.get("type") == "user":
                for b in content:
                    if not (isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error")):
                        continue
                    body = b.get("content")
                    body = body if isinstance(body, str) else _text(body) if isinstance(body, list) else ""
                    if DENIED.search(body or ""):
                        denied += 1
                    else:
                        n = names.get(b.get("tool_use_id") or "", "?")
                        errors[n] = errors.get(n, 0) + 1
    return {"tools": tools, "tool_errors": errors, "denied": denied, "turns": turns, "tokens": tokens}


def list_sessions(domain: str | None, since: str, exclude: list[str]) -> list[dict]:
    doms, out = domains(), []
    if domain and domain not in doms:
        sys.exit(f"unknown domain {domain!r}; configured: {', '.join(doms)}")
    for f, st in transcripts(parse_since(since)):
        sid = f.stem
        if any(sid.startswith(x) or x in str(f) for x in exclude):
            continue
        info = head_info(f)
        d = domain_of(f.parent.name, doms, info["cwd"])
        if domain and d != domain:
            continue
        out.append({"id": sid, "domain": d, "cwd": info["cwd"], "started": info["started"],
                    "updated": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime)),
                    "kb": round(st.st_size / 1024), "title": info["title"], "path": str(f)})
    return sorted(out, key=lambda s: s["updated"], reverse=True)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    ap = argparse.ArgumentParser(prog="scope.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sessions")
    s.add_argument("--domain")
    s.add_argument("--since", default="7d")
    s.add_argument("--exclude", nargs="*", default=[])
    m = sub.add_parser("messages")
    m.add_argument("path")
    m.add_argument("--since", default="")
    m.add_argument("--all", action="store_true")
    t = sub.add_parser("stats")
    t.add_argument("--domain")
    t.add_argument("--since", default="7d")
    t.add_argument("--exclude", nargs="*", default=[])
    sub.add_parser("domains")
    a = ap.parse_args(argv)
    if a.cmd == "domains":
        print(json.dumps(domains(), indent=1))
    elif a.cmd == "sessions":
        for row in list_sessions(a.domain, a.since, a.exclude):
            print(json.dumps(row, ensure_ascii=False))
    elif a.cmd == "messages":
        for msg in user_messages(a.path, a.since, a.all):
            print(json.dumps(msg, ensure_ascii=False))
    else:
        rows = list_sessions(a.domain, a.since, a.exclude)
        total = {"sessions": len(rows), "tools": {}, "tool_errors": {}, "denied": 0, "turns": 0,
                 "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}, "top_sessions": []}
        for r in rows:
            st = session_stats(Path(r["path"]))
            for k in ("tools", "tool_errors"):
                for n, c in st[k].items():
                    total[k][n] = total[k].get(n, 0) + c
            for k in total["tokens"]:
                total["tokens"][k] += st["tokens"][k]
            total["denied"] += st["denied"]
            total["turns"] += st["turns"]
            total["top_sessions"].append({"id": r["id"], "title": r["title"], "turns": st["turns"],
                                          "errors": sum(st["tool_errors"].values()), "denied": st["denied"]})
        for k in ("tools", "tool_errors"):
            total[k] = dict(sorted(total[k].items(), key=lambda kv: -kv[1]))
        total["top_sessions"] = sorted(total["top_sessions"], key=lambda r: -(r["errors"] + r["denied"]))[:10]
        print(json.dumps(total, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
