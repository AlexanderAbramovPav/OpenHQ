"""Read-only HQ records for scripts outside hq.py (the retro's lost.py, the Hindsight rebuild): state.json plus the
archive files.

hq.py moves closed records out of state.json into <coll>-archive.jsonl beside it (`hq.py archive`), and rotates a
full archive file into dated segments <coll>-archive-<first>-<last>[-n].jsonl. A reader that opens state.json alone
misses every archived record. This module is the one reader for those scripts, so the archive format lives in two
places only: here and hq_core.py (_archive_file / archive_index / recs_all); a test checks both give the same
records. Stdlib only, no hq_core import (large, with side effects at import); nothing here writes.

    import importlib.util  # by file path: never put openhq's scripts/ dir on sys.path
    spec = importlib.util.spec_from_file_location("hq_records", "<skills dir>/openhq/scripts/hq_records.py")
    hq_records = importlib.util.module_from_spec(spec); spec.loader.exec_module(hq_records)
    decisions = hq_records.records("decisions")          # {id: record}, live + archived, state wins
    state = hq_records.load_state(path)                  # state.json with the archived records merged in
"""
from __future__ import annotations  # runs under an older python3 too (the retro, a scheduled Hindsight rebuild)

import json
import os
import re

STATE = os.path.join(os.environ.get("OPENHQ_STATE") or os.path.expanduser("~/.local/state/openhq"), "state.json")
COLLS = ("decisions",)  # the collections hq.py archives (hq_core.ARCHIVE_NAMES)
SEGMENT_RE = re.compile(r"(" + "|".join(COLLS) + r")-archive-(\d{8})-(\d{8})(?:-(\d+))?\.jsonl")


def archive_files(coll: str, state_path: str = STATE) -> list[str]:
    """Every archive file of `coll` beside `state_path`, in read order: segments oldest first, then the live file."""
    if coll not in COLLS:
        raise ValueError(f"unknown collection {coll!r} (one of {', '.join(COLLS)})")
    d = os.path.dirname(state_path) or "."
    try:
        segs = [(m, n) for n in os.listdir(d) if (m := SEGMENT_RE.fullmatch(n)) and m[1] == coll]
    except OSError:
        segs = []
    segs.sort(key=lambda mn: (mn[0][2], mn[0][3], int(mn[0][4] or 1)))
    return [os.path.join(d, n) for _, n in segs] + [os.path.join(d, f"{coll}-archive.jsonl")]


def archived(coll: str, state_path: str = STATE) -> dict:
    """{str(id): record} of the archive of `coll`: the last line of an id wins, a torn line is skipped, archived_ms
    is dropped (a record reads as it was in state), {} when there is none."""
    out: dict = {}
    for p in archive_files(coll, state_path):
        try:
            f = open(p, "rb")
        except OSError:
            continue
        with f:
            for raw in f:
                try:
                    r = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("id") is not None:
                    r.pop("archived_ms", None)
                    out[str(r["id"])] = r
    return out


def records(coll: str, state: dict | None = None, state_path: str = STATE) -> dict:
    """{str(id): record} of `coll`: the archive under state.json (state wins on a duplicate id: a crash between the
    archive append and the state write leaves a record in both). `state` = an already loaded state.json at
    `state_path`; else it is read here (a missing or broken file raises: a wrong path must be loud)."""
    if state is None:
        with open(state_path) as f:
            state = json.load(f)
    live = state.get(coll) or {}
    arch = archived(coll, state_path)
    return {**arch, **live} if arch else dict(live)


def load_state(state_path: str = STATE, colls=COLLS) -> dict:
    """state.json with `colls` replaced by their merged records (live + archived)."""
    with open(state_path) as f:
        state = json.load(f)
    return {**state, **{c: records(c, state, state_path) for c in colls}}
