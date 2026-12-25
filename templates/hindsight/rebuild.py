#!/usr/bin/env python3
"""Rebuild the Hindsight index from HQ's sources (off by default; docs/integrations.md turns it on).

  rebuild.py               build the corpus, send new and changed documents, delete removed memory files, wait
  rebuild.py --dry-run     build the corpus and print what it would send; no network, nothing written
  rebuild.py --since 7d    deja recap window (default: days since the last `done` with deja + 2, at most 30)
  rebuild.py --corpus F    also write the corpus as JSONL to F (to inspect it)

Sources, read live, each document keyed by where it came from so an answer can be checked:
  memory files   the HQ home's Claude Code memory dir + `memory_dirs` from hindsight.toml   id: ~/…/memory/x.md
  decisions      HQ's ledger (state.json + its archive of closed ones)                     id: decision:<n>
  holds          HQ's standing constraints (state.json)                                    id: hold:H<n>
  timeline       HQ's notes, corrections, verdicts, past events (timeline.jsonl)          id: timeline:<id>
  deja recaps    what past sessions concluded, when deja is on PATH and `deja = true`      id: deja:<harness>:<id>

Only memory-file documents are ever deleted (when the file is gone). Decisions, holds, notes and older recaps stay.
Every run appends to ~/.local/state/openhq/hindsight/rebuild.log; a full success ends with a `done` line, which
`hs` reads as the index age. Exit codes: 0 done; 75 the API does not answer (a scheduler retries later);
1 error; 4 the deadline passed with work still queued; 5 new failed operations on the server.
Each new or changed document costs the server LLM calls (fact extraction, then consolidation): the first run is
the expensive one; later runs send only what changed.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(os.path.realpath(__file__)).parent))
import hindsight_common as hc  # noqa: E402

# The other parts of the kit are loaded by file path: openhq's scripts/ never goes on sys.path (its module names would
# shadow ours). Installed: <claude dir>/skills/openhq/scripts beside <claude dir>/openhq/hindsight; the kit has the same layout.
def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        name, Path(os.path.realpath(__file__)).parents[2] / "skills" / "openhq" / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# closed decisions move into an archive beside state.json: read them through openhq's hq_records
hq_records = _load("hq_records")
deja_sessions = _load("deja_sessions")

BATCH = 10
DEJA_CAP = 2000  # newest sessions read per run; the rest is counted in the log as `deja not read`
NOTE_KINDS = {"note", "correction", "verdict", "past", "hold"}


def claude_projects() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser() / "projects"


def hq_home() -> Path:
    try:
        return Path((hc.KIT_CONFIG / "home").read_text().strip()).expanduser()
    except OSError:
        return Path(os.environ.get("OPENHQ_HOME") or Path.home() / "openhq").expanduser()


def project_dir(path: Path) -> Path:
    """Claude Code's folder for a project: the absolute path with every non-alphanumeric character as `-`."""
    return claude_projects() / re.sub(r"[^A-Za-z0-9]", "-", str(path.expanduser().resolve()))


def memory_dirs(cfg: dict) -> list[Path]:
    dirs = [project_dir(hq_home()) / "memory"] + [Path(d).expanduser() for d in cfg.get("memory_dirs") or []]
    return list(dict.fromkeys(dirs))


def iso_ms(ms) -> str | None:
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).isoformat() if ms else None


def is_memory_id(doc_id: str) -> bool:
    return doc_id.endswith(".md") and (doc_id.startswith("~/") or doc_id.startswith("/"))


def corpus(cfg: dict, since: str) -> tuple[list[dict], dict]:
    docs, counts = [], {}

    def add(kind: str, d: dict):
        docs.append(d)
        counts[kind] = counts.get(kind, 0) + 1

    for d in memory_dirs(cfg):
        for f in sorted(d.glob("*.md")) if d.is_dir() else []:
            if f.name == "MEMORY.md":  # the index of the others, not a fact
                continue
            add("memory", {"document_id": hc.tilde(f), "content": f.read_text(errors="replace"),
                           "timestamp": iso_ms(f.stat().st_mtime * 1000), "context": "memory file"})
    try:
        state = hq_records.load_state(str(hc.STATE / "state.json"))  # with the archived decisions
    except (OSError, ValueError):
        state = {}
    for dec in sorted((state.get("decisions") or {}).values(), key=lambda x: x.get("id", 0)):
        body = {k: dec.get(k) for k in ("id", "summary", "proposal", "status", "note", "repo", "workspace")}
        if dec.get("superseded"):  # a later fact replaced it: the document says so (decision supersede)
            sup = dec["superseded"]
            body["superseded"] = {"at": iso_ms(sup.get("at_ms")), "note": sup.get("note"), "by": sup.get("by")}
        body.update(opened=iso_ms(dec.get("opened_ms")), closed=iso_ms(dec.get("closed_ms")))
        add("decisions", {"document_id": f"decision:{dec['id']}", "content": json.dumps(body, ensure_ascii=False),
                          "timestamp": body["opened"], "context": "HQ decision ledger record"})
    for h in sorted((state.get("holds") or {}).values(), key=lambda x: x.get("id", 0)):
        text = (f"hold H{h['id']} [{h.get('status')}] on {', '.join(h.get('refs') or [])}: {h.get('reason')}"
                + (f" (lift when: {h['lift']})" if h.get("lift") else "") + (f" repo={h['repo']}" if h.get("repo") else ""))
        add("holds", {"document_id": f"hold:H{h['id']}", "content": text, "timestamp": iso_ms(h.get("created_ms")),
                      "context": "HQ hold (standing constraint)"})
    try:
        lines = (hc.STATE / "timeline.jsonl").read_text().splitlines()
    except OSError:
        lines = []
    for i, line in enumerate(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("kind") not in NOTE_KINDS:
            continue
        eid = e.get("id") or f"{e.get('epoch')}:{i}"
        add("timeline", {"document_id": f"timeline:{eid}", "timestamp": e.get("ts"), "context": "HQ timeline note",
                         "content": f"[{e.get('ts')}] ({e.get('kind')}, repo={e.get('repo')}) {e.get('text')}"})
    recaps = []
    if cfg.get("deja", True) and shutil.which("deja"):
        try:
            recaps, left = deja_recaps(since, cfg.get("deja_projects") or [])
            if left:
                counts["deja not read"] = left
        except (RuntimeError, ValueError, OSError) as e:  # the other sources still count
            print(f"rebuild: deja recaps skipped ({e})", file=sys.stderr)
            counts["deja skipped"] = 1
    for s in recaps:
        content = (f"Session {s['harness']}:{s['id']} project={s['project']} when={s['when']} "
                   f"title={s['title']}\n" + "\n".join(f"- {ln}" for ln in s["lines"]))
        add("deja", {"document_id": f"deja:{s['harness']}:{s['id']}", "content": content,
                     "timestamp": s["when"], "context": "deja recap of a past agent session"})
    return docs, counts


def deja_recaps(since: str, projects: list[str]) -> tuple[list[dict], int]:
    """The sessions that concluded something, and how many were not read."""
    res = deja_sessions.recap(since, cap=DEJA_CAP, refresh=True, keep=lambda s: not projects or any(
        x in str(s.get("project") or "") for x in projects))
    for w in res["warnings"]:
        print(f"rebuild: {w}", file=sys.stderr)
    return res["sessions"], res["in_window"] - res["read"] + res["unread"]


def default_since() -> str:
    """Days since the last `done` + 2 (overlap), at most 30; 30 on the first run. A run that had to skip deja does not
    count: the next good one goes back over its days."""
    try:
        lines = (hc.HS_STATE / "rebuild.log").read_text().splitlines()
    except OSError:
        lines = []
    done, skipped = None, False
    for ln in lines:
        if " start: " in ln:
            skipped = "deja skipped" in ln
        elif not skipped and re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d done", ln.strip()):
            done = ln.strip()[:10]
    if not done:
        return "30d"
    return f"{min(30, (datetime.date.today() - datetime.date.fromisoformat(done)).days + 2)}d"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Run:
    def __init__(self, cfg: dict, deadline: float):
        self.cfg, self.deadline = cfg, deadline
        hc.HS_STATE.mkdir(parents=True, exist_ok=True)
        self.logf = (hc.HS_STATE / "rebuild.log").open("a")

    def log(self, msg: str):
        self.logf.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
        self.logf.flush()
        print(msg, flush=True)

    def api(self, method: str, rest: str = "", body=None):
        return hc.call(self.cfg, method, hc.bank_path(self.cfg, rest), body)

    def stored_ids(self) -> set[str]:
        out, offset = set(), 0
        while True:
            page = self.api("GET", f"/documents?limit=500&offset={offset}") or {}
            items = page.get("items") or []
            out |= {it["id"] for it in items if it.get("id")}
            offset += len(items)
            if not items or offset >= (page.get("total") or 0):
                return out

    def stats(self) -> dict:
        return self.api("GET", "/stats") or {}

    def busy(self) -> int:
        st = self.stats()
        ops = st.get("operations_by_status") or {}
        return (ops.get("pending") or 0) + (ops.get("processing") or 0) + (st.get("pending_consolidation") or 0)

    def sync(self, docs: list[dict]) -> int:
        hashes_f = hc.HS_STATE / "hashes.json"
        try:
            sent = json.loads(hashes_f.read_text()).get(self.cfg["bank"]) or {}
        except (OSError, ValueError):
            sent = {}
        self.api("PUT", "", {})  # create the bank when it is new; an existing one keeps its profile
        failed_before = self.stats().get("failed_operations") or 0
        stored = self.stored_ids()
        todo = [d for d in docs if d["document_id"] not in stored or sent.get(d["document_id"]) != sha(d["content"])]
        current = {d["document_id"] for d in docs}
        removed = sorted(i for i in stored if is_memory_id(i) and i not in current)
        for i in range(0, len(todo), BATCH):
            items = [{"content": d["content"], "document_id": d["document_id"], "context": d["context"],
                      "metadata": {"source_id": d["document_id"]}, **({"timestamp": d["timestamp"]} if d.get("timestamp") else {})}
                     for d in todo[i:i + BATCH]]
            self.api("POST", "/memories", {"items": items, "async": True})
        for doc_id in removed:
            self.api("DELETE", f"/documents/{urllib.parse.quote(doc_id, safe='')}")
        new = sum(1 for d in todo if d["document_id"] not in stored)
        self.log(f"bank {self.cfg['bank']}: corpus={len(docs)} stored={len(stored)} retain={len(todo)} "
                 f"(new {new}, changed {len(todo) - new}) deleted={len(removed)}")
        sent = {d["document_id"]: sha(d["content"]) for d in docs}
        try:
            allh = json.loads(hashes_f.read_text())
        except (OSError, ValueError):
            allh = {}
        allh[self.cfg["bank"]] = sent
        hashes_f.write_text(json.dumps(allh, indent=0) + "\n")
        # Async work can reach /stats a few seconds after the POST: with something queued, idle counts only after a
        # busy state was seen or 120 s passed, so a run never reports done with documents still unprocessed.
        queued_at, seen_busy, last = time.time(), False, 0.0
        while True:
            n = self.busy()
            if n:
                seen_busy = True
            elif not todo or seen_busy or time.time() - queued_at > 120:
                break
            if time.time() > self.deadline:
                self.log(f"deadline reached, {n} operations still queued")
                return 4
            if time.time() - last > 300:
                self.log(f"waiting: {n} operations queued")
                last = time.time()
            time.sleep(float(os.environ.get("HS_POLL_S", "15")))
        failed = (self.stats().get("failed_operations") or 0) - failed_before
        if failed > 0:
            self.log(f"{failed} operations failed on the server (see its log)")
            return 5
        return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="rebuild.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--since", default=None)
    ap.add_argument("--corpus", default=None)
    ap.add_argument("--deadline-min", type=float, default=85)
    a = ap.parse_args(argv)
    cfg = hc.load_config()
    since = a.since or default_since()
    docs, counts = corpus(cfg, since)
    summary = ", ".join(f"{k} {v}" for k, v in counts.items()) or "nothing"
    if a.corpus:
        Path(a.corpus).write_text("".join(json.dumps(d, ensure_ascii=False) + "\n" for d in docs))
    if a.dry_run:
        print(f"dry run: bank {cfg['bank']} at {cfg['api']}; corpus {len(docs)} documents ({summary}); deja window {since}")
        print("memory dirs: " + ", ".join(hc.tilde(d) for d in memory_dirs(cfg)))
        return 0
    started = False
    if not hc.up(cfg):
        if cfg.get("start") and hc.run_cmd(cfg["start"]) == 0:
            started = True
            for _ in range(60):
                if hc.up(cfg):
                    break
                time.sleep(2)
        if not hc.up(cfg):
            print(f"rebuild: {cfg['api']} does not answer; try again later", file=sys.stderr)
            return 75
    run = Run(cfg, time.time() + a.deadline_min * 60)
    run.log(f"start: corpus {len(docs)} documents ({summary}); deja window {since}")
    try:
        rc = run.sync(docs)
    except hc.Down as e:
        run.log(f"API went away: {e}")
        rc = 75
    except RuntimeError as e:
        run.log(f"error: {e}")
        rc = 1
    finally:
        if started and cfg.get("stop"):
            hc.run_cmd(cfg["stop"])
    if rc == 0:
        run.log("done")
    run.logf.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
