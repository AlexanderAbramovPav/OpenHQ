#!/usr/bin/env python3
"""The one place where OpenHQ reads past sessions from deja (optional tool, docs/integrations.md). Stdlib only.

  deja_sessions.py recap [--since 7d] [--project NAME] [--limit N] [--json]   what each session concluded
  deja_sessions.py check            exit 1 and one line when deja lacks a command that OpenHQ runs or tells agents to run

deja 0.26 removed its own `recap`. This one needs only `deja last --json` and `deja show --json`. A failure is a
DejaError with one line. Reads never refresh the index (DEJA_NO_AUTO_INDEX): a refresh can take longer than a session
start may wait. A caller that needs the newest sessions passes refresh=True."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

SESSION_CAP = 400  # newest sessions read per call; the rest is counted in the result
TAIL = 200         # messages per session, from the end (the most `deja show` gives at once)
PER_SESSION = 3
LINE_MIN, LINE_MAX = 40, 220
WORKERS = 4


class DejaError(RuntimeError):
    """One clear line: which deja command did not answer, and how."""


def _run(args: list[str], timeout: float) -> str:
    cmd = "deja " + " ".join(a for a in args[:2] if a.isalpha())
    try:
        p = subprocess.run(["deja", *args], capture_output=True, text=True, errors="replace", timeout=max(timeout, 0.1),
                           env={**os.environ, "DEJA_NO_AUTO_INDEX": "1"}, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise DejaError(f"`{cmd}` gave no answer in {timeout:.0f} s") from None
    except OSError as e:
        raise DejaError(f"`{cmd}` did not start: {e.strerror or e}") from None
    if p.returncode:
        said = [ln for ln in (p.stderr or p.stdout).splitlines() if ln.strip()]
        raise DejaError(f"`{cmd}` exit {p.returncode}: {said[-1][:160] if said else 'no output'}")
    return p.stdout


def _json(args: list[str], timeout: float):
    out = _run(args, timeout)
    try:
        return json.loads(out)
    except ValueError:
        raise DejaError(f"`deja {args[0]}` gave no JSON: {out.strip()[:80]!r}") from None


def _need(obj, fields: str, cmd: str) -> None:
    missing = [f for f in fields.split() if not isinstance(obj, dict) or f not in obj]
    if missing:
        raise DejaError(f"`deja {cmd}` has no field {', '.join(missing)}")


def refresh_index(timeout: float = 900) -> str | None:
    """Read new transcripts into the index once. A warning, or None. A slow refresh is left running, never killed: a
    stopped one can make the next one rebuild everything."""
    try:
        p = subprocess.Popen(["deja", "index", "--quiet"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        code = p.wait(timeout)
    except subprocess.TimeoutExpired:
        return f"`deja index` still runs after {timeout:.0f} s: read from the index as it was"
    except OSError as e:
        return f"`deja index` did not start: {e.strerror or e}"
    return None if code in (0, 3) else f"`deja index` exit {code}: read from the index as it was"  # 3 = some lines unread


def sessions(since: str, project: str | None = None, timeout: float = 60) -> list[dict]:
    """The sessions of the window, newest first, without the memory files that deja 0.26 lists as sessions."""
    j = _json(["last", "100000", "--since", since, "--json", *(["--project", project] if project else [])], timeout)
    _need(j, "sessions", "last --json")
    got = j["sessions"] or []
    for s in got:
        _need(s, "id harness updated", "last --json")
    if got and not any(s.get("project") for s in got):  # may be empty for one session; gone for all drops every filter's rows
        raise DejaError("`deja last --json` has no field project")
    out = [s for s in got if not s["id"].startswith("claude-memory-")]
    return sorted(out, key=lambda s: s["updated"], reverse=True)


def assistant_texts(harness: str, sid: str, timeout: float = 60) -> list[str]:
    """What the agent wrote in the last TAIL messages of a session, oldest first."""
    args, end = ["show", f"{harness}:{sid}", "--json", "--limit", str(TAIL)], time.monotonic() + timeout
    j = _json(args, timeout)
    _need(j, "session window", "show --json")
    _need(j["window"], "total", "show --json window")
    total = j["window"]["total"]
    if not isinstance(total, int):
        raise DejaError("`deja show --json` window.total is no number")
    if total > TAIL:
        j = _json([*args, "--offset", str(total - TAIL)], end - time.monotonic())
        _need(j, "session", "show --json")
    _need(j["session"], "messages", "show --json session")
    msgs = j["session"]["messages"] or []
    if total and not msgs:
        raise DejaError(f"`deja show --json` gives none of its {total} messages")
    for m in msgs:
        _need(m, "role text", "show --json message")
        if not isinstance(m["text"], str):
            raise DejaError("`deja show --json` message text is no string")
    return [m["text"] for m in msgs if m["role"] == "assistant"]


# ---- which lines a session concludes with: a message that settles something first, else its last message ----
MARKERS = re.compile(r"(?<!\w)(?:decision:|root cause|because|the fix|fixed|decided|instead of|turned out|the problem was"
                     r"|solution|conclusion|works now|passes now|merged|released|chose|won't work|now lives|now goes"
                     r"|by default|settled on|went with|ended up|in the end|opted for)", re.I)
NOISE = re.compile(r"<local-command|<command-|<task-notification|<teammate-message|<bash-|<system-reminder|<deja-recall"
                   r"|tool_use|tool_result", re.I)
PROCESS = re.compile(r"report sent|review complete|nothing to act on|nothing new to report|i'll continue|let me know"
                     r"|status so far|report delivered|here is the|déjà vu:", re.I)
OPENERS = re.compile(r"(?:verify |read |use |make sure|note that|remember to|do not |don't |always |never |you must"
                     r"|you should|now let me|let me |i'll now|i will now|first, let me|next, let me|i'm going to)", re.I)
MASKS = ((re.compile(r"\b[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b", re.I), "[email]"),
         (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "[ip]"),
         (re.compile(r"\b(?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}\b|(?<![\w:])(?=[0-9a-f:]*\d)(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*)?"
                     r"::(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4})*)?(?![\w:])", re.I), "[ip]"),
         (re.compile(r"(?<![\w./-])[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:local|internal|lan|corp|home|svc|intranet|localdomain)"
                     r"(?![\w-]|\.\w)", re.I), "[host]"),
         (re.compile(r"(?:/Users/|/home/)[^/\s\"'<>:]+"), "~"))


def _sentences(text: str) -> list[str]:
    body = "\n".join(ln for ln in text.splitlines() if not re.match(r"\s*#{1,6}\s", ln))  # a heading is no sentence
    out: list[str] = []
    for p in re.split(r"(?<=[.!?])\s+", " ".join((body.strip() or text).split())):
        if out and re.fullmatch(r"\W*\d+\.", out[-1]):  # "1." is a list number, not a sentence
            out[-1] += " " + p
        elif p:
            out.append(p)
    return out


def _trim(line: str) -> str:
    line = line.split("##")[0].strip()
    if "```" in line:
        return ""
    line = line.lstrip("-*•#:,;) \t")
    if line.count("**") % 2:  # the line began inside a bold run
        line = line.split("**", 1)[1].lstrip("-*•#:,;) \t") if not line.endswith("**") else line[:-2]
    if PROCESS.search(line) or OPENERS.match(line) or len(line) < LINE_MIN:
        return ""
    for rx, to in MASKS:  # before the cut: the mask does not know half an address
        line = rx.sub(to, line)
    if len(line) > LINE_MAX:
        stop = max((m.end() for m in re.finditer(r"[.!?](?=\s)", line[:LINE_MAX + 1])), default=0)
        line = line[:stop] if stop > LINE_MAX // 2 else line[:LINE_MAX].rsplit(" ", 1)[0] + "…"
    return line.strip()


def conclusions(texts: list[str], most: int = PER_SESSION) -> list[str]:
    """Up to `most` lines: messages with a marker word, newest first, then the last message."""
    msgs, seen = [], set()
    for t in texts:
        t = "\n".join(ln for ln in t.splitlines() if not ln.lower().startswith("déjà vu:")).strip()
        key = " ".join(t.lower().split())[:60]
        if not t or key in seen or NOISE.search(t):
            continue
        seen.add(key)
        msgs.append(t)
    marked = [t for t in msgs if MARKERS.search(t)]
    out, kept = [], []
    for t in marked[::-1] + [t for t in msgs[-1:] if t not in marked]:
        parts = _sentences(t)
        lead = _trim(" ".join(parts[:2]))
        if not lead or not MARKERS.search(lead):  # the opening settles nothing: take the sentence that does
            lead = next((x for p in parts if MARKERS.search(p) and (x := _trim(p))), lead)
        words = {w for w in re.findall(r"\w+", lead.lower()) if len(w) > 3}
        if not words or any(len(words & k) >= 0.5 * min(len(words), len(k)) for k in kept):
            continue  # nothing usable, or the same thought again
        kept.append(words)
        out.append(lead)
        if len(out) >= most:
            break
    return out


def recap(since: str = "7d", project: str | None = None, keep=None, cap: int = SESSION_CAP, refresh: bool = False,
          timeout: float = 600) -> dict:
    """{"sessions": [{harness, id, project, title, when, lines}], "in_window", "read", "unread", "warnings"}, newest
    first, only sessions with lines. `keep(session)` filters before anything is read; cap 0 = read all. DejaError when
    deja does not answer, when over a tenth of the sessions cannot be read, or at the deadline."""
    warnings = [w] if refresh and (w := refresh_index()) else []
    end = time.monotonic() + timeout
    found = [s for s in sessions(since, project, timeout) if keep is None or keep(s)]
    todo = found[:cap] if cap else found

    def one(s):
        try:
            left = end - time.monotonic()
            if left <= 0:
                raise DejaError(f"{len(todo)} sessions not read within {timeout:.0f} s")
            return assistant_texts(s["harness"], s["id"], left)
        except DejaError as e:
            return e
    with ThreadPoolExecutor(WORKERS) as pool:
        got = list(pool.map(one, todo))
    bad = [r for r in got if isinstance(r, DejaError)]
    if len(bad) > len(todo) / 10:
        raise bad[0]
    if len(todo) >= 10 and not any(got):
        raise DejaError(f"`deja show --json` has no assistant message in {len(todo)} sessions")
    rows = [{"harness": s["harness"], "id": s["id"], "project": s.get("project") or "", "title": s.get("title") or "",
             "when": s["updated"], "lines": lines}
            for s, r in zip(todo, got) if not isinstance(r, DejaError) and (lines := conclusions(r))]
    return {"sessions": rows, "in_window": len(found), "read": len(todo), "unread": len(bad), "warnings": warnings}


# ---- the check. A new deja command in OpenHQ's code or in its texts for agents belongs here (test_deja.py holds it) ----
READS = ("last", "show")                     # asked for the fields that this file reads
NAMED = ("index", "handoff", "fix", "how")   # run or named elsewhere: asked only whether they exist


def check(timeout: float = 20) -> str | None:
    """None when deja has every command OpenHQ uses, with the fields it reads; else one line that names what broke. An
    empty index is no fault. Reads only."""
    bad: list[str] = []

    def probe(cmd, fn):
        try:
            return fn()
        except DejaError as e:
            bad.append(str(e))
        except Exception as e:  # noqa: BLE001 - an answer in a form nobody foresaw is a broken command too
            bad.append(f"`deja {cmd}` answers in another form ({type(e).__name__}: {e})")

    def show(newest):
        if newest and not any([assistant_texts(s["harness"], s["id"], timeout) for s in newest]) and len(newest) == 10:
            raise DejaError("`deja show --json` has no assistant message in the 10 newest sessions")
    newest = probe("last", lambda: sessions("30d", None, timeout)[:10])
    probe("show", lambda: show(newest))
    try:
        _run(["help", "last"], timeout)
        by_name = NAMED if newest else ("show", *NAMED)
    except DejaError:
        by_name = ()  # this deja has no help for single commands: its silence says nothing about them
    for cmd in by_name:
        probe(cmd, lambda: _run(["help", cmd], timeout))
    if not bad:
        return None
    try:
        version = _run(["--version"], timeout).strip()
    except DejaError:
        version = "deja"
    if all("gave no answer in" in b for b in bad):  # slow is not gone: without an index deja reads every transcript
        return f"{version} is too slow for OpenHQ: " + "; ".join(bad) + ". Run `deja index` once, then check again"
    return (f"{version} lacks something OpenHQ uses: " + "; ".join(bad)
            + ". Update OpenHQ, or install the deja version you had before")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("recap")
    r.add_argument("--since", default="7d")
    r.add_argument("--project")
    r.add_argument("--limit", type=int, default=SESSION_CAP, help="newest sessions read; 0 = all")
    r.add_argument("--json", action="store_true")
    sub.add_parser("check")
    a = ap.parse_args(argv)
    if a.cmd == "check":
        line = check()
        print(line or "deja has every command that OpenHQ uses")
        return 1 if line else 0
    try:
        res = recap(a.since, a.project, cap=a.limit)
    except DejaError as e:
        print(f"deja_sessions: {e}", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0
    print(f"last {a.since}: {res['in_window']} sessions, newest {res['read']} read, {len(res['sessions'])} concluded something")
    by: dict[str, list] = {}
    for s in res["sessions"]:
        by.setdefault(s["project"] or "(no project)", []).append(s)
    for p, rows in by.items():
        print(f"\n{p}")
        for s in rows:
            print("\n".join(f"  · {ln}" for ln in s["lines"]) + f"\n    {s['when'][:16]} · {s['harness']}:{s['id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
