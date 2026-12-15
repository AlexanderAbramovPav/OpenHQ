#!/usr/bin/env python3
"""Still lost? Report lines that asked HQ for a next step, matched against hq.py decisions, tasks and follow-ups.

usage: lost.py [--since 8d|YYYY-MM-DD] [--all] [--reports DIR] [--state FILE]

Reads the period's reports ($OPENHQ_STATE/reports/T*.md, default ~/.local/state/openhq; by mtime) and takes:
- every top-level item (bullet, numbered line, table row) under a heading that names "For HQ" or "Not done"
  (until the next heading of that level or higher);
- `NEXT:` lines, except `NEXT: none ...`;
- lines labelled `gap:` / `**Gap:**` / `Not done:`.
Each line is matched against the decisions, tasks and follow-ups opened from 6 h before its task started (else the
report's mtime): an explicit ref (T<n>, #<PR>, decision N) shared with one of them, else word overlap (cosine >= 0.2,
at least 3 words). A line whose report is already routed is `linked`, never `lost?`: some decision, task or follow-up
names the report's T<n> (`named_by`), or its task was closed with `--next KIND:REF` (`next`).
Output: JSON lines {report, written, named_by, next, kind, line, best: {type, id, status, score, why} | null,
verdict}, `lost?` only unless --all. Candidates, never obligations: the retro reads each one before it keeps it.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scope import parse_since  # noqa: E402

# hq.py moves closed decisions into an archive beside state.json: read them through openhq's hq_records, loaded
# by file path (openhq's scripts/ never goes on sys.path: its module names would shadow ours)
_spec = importlib.util.spec_from_file_location(
    "hq_records", Path(__file__).resolve().parents[2] / "openhq" / "scripts" / "hq_records.py")
hq_records = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hq_records)

STATE_DIR = Path(os.environ.get("OPENHQ_STATE") or Path.home() / ".local/state/openhq")
REPORTS = str(STATE_DIR / "reports")
STATE = str(STATE_DIR / "state.json")
QUOTED = r"\u00ab[^\u00bb]*\u00bb"  # words in guillemets: a quote, not a section name
HEADING = re.compile(r"^(#{1,6})\s+(.*)")
SECTION = re.compile(r"\b(?:for hq|not done)\b", re.I)
NOT_SECTION = re.compile(r"^(?:english )?summary|^verification|" + QUOTED, re.I)  # summaries, checks, quotes
NEXT = re.compile(r"^\s*(?:[-*]\s*)?\**NEXT\**:(?!\s*none\b)\s*(.+)", re.I)
TABLE_SEP = re.compile(r"^\|[\s|:-]*$")
LABEL = re.compile(r"^\s*(?:[-*]\s*)?\**(?:gap|not done)\**\s*:\**\s*(.+)", re.I)
REF = re.compile(r"\bT\d{2,4}\b|[\w.-]+#\d+\b|#\d{4,6}\b|\bdecision \d{2,4}\b", re.I)  # a bare #N under 4 digits is ambiguous
WORD = re.compile(r"[^\W\d_][\w-]{3,}")
STOP = set("""this that with from have will would should could into when then than also only were been they them their
what which while after before about over under more most less very just does done need needs next none same each every
there here other like make made still because where should report line lines task tasks open""".split())
SLACK_MS = 6 * 3600_000
MIN_COMMON, THRESHOLD = 3, 0.2
DECISION_FIELDS = ("summary", "proposal")  # what `hq.py decision open` stores


def words(text):
    return {w.lower() for w in WORD.findall(text or "") if w.lower() not in STOP}


def refs(text):
    """T<n>, repo#N (or a bare #NNNN PR), decision N."""
    out = set()
    for r in REF.findall(text or ""):
        r = r.lower().replace("decision ", "d")
        out.add(r.split("/")[-1] if "#" in r else r)  # org/backend#14 -> backend#14
    return out


def obligation_lines(text):
    """[(kind, line)] of one report."""
    out, section, in_code = [], None, False
    rows = text.splitlines()
    for i, raw in enumerate(rows):
        line = raw.rstrip()
        if line.lstrip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        h = HEADING.match(line)
        if h:
            level = len(h.group(1))
            if section and level <= section[0]:
                section = None
            title = re.sub(QUOTED, "", h.group(2))
            if SECTION.search(title) and not NOT_SECTION.search(title):
                section = (level, "for-hq" if "hq" in h.group(2).lower() else "not-done")
            continue
        m = NEXT.match(line)
        if m:
            out.append(("next", m.group(1).strip()))
            continue
        m = LABEL.match(line)
        if m:
            out.append(("gap", m.group(1).strip()))
            continue
        header = line.startswith("|") and i + 1 < len(rows) and TABLE_SEP.match(rows[i + 1].strip())
        if section and re.match(r"^(?:[-*] |\d+[.)] |\| )", line) and not TABLE_SEP.match(line) and not header:
            out.append((section[1], line.strip()))  # top-level items only; indented sub-items belong to their parent
    return out


def candidates(state, since_ms):
    """Decisions, tasks and follow-ups opened since since_ms: [(type, id, status, text)]."""
    out = []
    for d in (state.get("decisions") or {}).values():
        if (d.get("opened_ms") or 0) >= since_ms:
            out.append(("decision", d.get("id"), d.get("status"),
                        f"decision {d.get('id')} " + " ".join(str(d.get(k) or "") for k in DECISION_FIELDS)))
    for t in (state.get("tasks") or {}).values():
        if (t.get("created_ms") or 0) >= since_ms:
            out.append(("task", t.get("id"), t.get("status"), f"{t.get('id')} {t.get('title')} {t.get('task')}"))
    for f in (state.get("followups") or {}).values():
        if (f.get("created_ms") or 0) >= since_ms:
            out.append(("followup", f.get("id"), f.get("status"), str(f.get("text") or "")))
    return out


def best_match(line, cands, own):
    lr, lw = refs(line) - own, words(line)
    best = None
    for typ, cid, status, text in cands:
        shared, cw = lr & refs(text), words(text)
        common = len(lw & cw)  # cosine over word sets: a long brief does not match every line
        score = 1.0 if shared else (common / (len(lw) * len(cw)) ** 0.5 if common >= MIN_COMMON else 0.0)
        if best is None or score > best["score"]:
            best = {"type": typ, "id": cid, "status": status, "score": round(score, 2),
                    "why": ("ref " + ", ".join(sorted(shared))) if shared else "words"}
    return best


def scan(cut: dt.datetime, reports=REPORTS, state=None, everything=False):
    if state is None:
        state = hq_records.load_state(STATE)
    out = []
    for p in sorted(glob.glob(os.path.join(reports, "T*.md"))):
        mtime = dt.datetime.fromtimestamp(os.path.getmtime(p), dt.timezone.utc)
        if mtime < cut:
            continue
        tid = os.path.basename(p).split(".")[0].split("-")[0]
        own = {tid.lower()}
        task = (state.get("tasks") or {}).get(tid) or {}
        # window from the task's start: a report edited later must not turn handled lines into "lost?"
        start_ms = task.get("created_ms") or mtime.timestamp() * 1000
        cands = candidates(state, start_ms - SLACK_MS)
        named_by = sorted({f"{typ} {cid}" for typ, cid, _, text in cands
                           if re.search(rf"\b{tid}\b", text) and str(cid) != tid})
        nxt = task.get("next") or None
        with open(p, encoding="utf-8", errors="replace") as f:
            lines = obligation_lines(f.read())
        for kind, line in lines:
            b = best_match(line, cands, own)
            verdict = "matched" if b and b["score"] >= THRESHOLD else ("linked" if named_by or nxt else "lost?")
            if everything or verdict == "lost?":
                out.append({"report": os.path.basename(p), "written": mtime.strftime("%Y-%m-%dT%H:%MZ"),
                            "named_by": named_by, "next": nxt, "kind": kind, "line": line[:400],
                            "best": b if b and b["score"] > 0 else None, "verdict": verdict})
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default="8d")
    ap.add_argument("--all", action="store_true", help="also print the lines that matched or are linked")
    ap.add_argument("--reports", default=REPORTS)
    ap.add_argument("--state", default=STATE)
    a = ap.parse_args(argv)
    cut = dt.datetime.fromtimestamp(parse_since(a.since), dt.timezone.utc)
    try:
        state = hq_records.load_state(a.state)  # with the archived decisions
    except (OSError, ValueError) as e:
        sys.exit(f"lost.py: cannot read {a.state}: {e}")
    for row in scan(cut, a.reports, state, a.all):
        print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    main()
