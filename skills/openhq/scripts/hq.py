#!/usr/bin/env python3
"""openhq launcher. The code lives in hq_core.py: Python compiles a script it runs from source on every start, but
caches the bytecode of a module it imports, so this launcher keeps each hq.py call fast and small.
Run as a script: hq_core.main() with the same argv, exit codes and stdin. Imported (`import hq` in tests and helper
scripts): the name `hq` is hq_core itself, so `hq.X` and mock.patch("hq.X") reach the real globals.
Keep this file a launcher only (tests/test_launcher.py caps its size)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import hq_core  # noqa: E402

if __name__ == "__main__":
    hq_core.main()
else:
    sys.modules[__name__] = hq_core
