#!/usr/bin/env python3
"""A stand-in for the `orca` CLI that serves tests/fixtures/sample-orca.json (read commands only).

Use it to try HQ without Orca, or in the sandbox install test:
    ORCA_CLI_COMMAND="python3 path/to/fake_orca.py" is not supported (one word only); put a wrapper named `orca`
    on PATH instead, or set ORCA_CLI_COMMAND to this file (it is executable).
Write commands (`terminal send`, `worktree create`, ...) print an error: HQ's dry runs never call them."""
import json
import os
import sys
from pathlib import Path

FIXTURE = Path(os.environ.get("FAKE_ORCA_FIXTURE") or Path(__file__).with_name("fixtures") / "sample-orca.json")


def main(argv):
    d = json.loads(FIXTURE.read_text())
    args = [a for a in argv if a != "--json"]
    def out(result):
        print(json.dumps({"ok": True, "result": result}))
        return 0
    if args[:1] == ["status"]:
        return out({"running": True, "version": "fake"})
    if args[:2] in (["worktree", "ps"], ["worktree", "list"]):
        return out({"worktrees": d["worktrees"]})
    if args[:2] == ["terminal", "list"]:
        return out({"terminals": d["terminals"]})
    if args[:2] == ["terminal", "read"]:
        h = args[args.index("--terminal") + 1] if "--terminal" in args else ""
        scr = (d.get("screens") or {}).get(h) or {"tail": []}
        return out({"terminal": {"handle": h, **scr}})
    print(json.dumps({"ok": False, "error": {"message": f"fake orca: {' '.join(args)} is not supported"}}))
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
