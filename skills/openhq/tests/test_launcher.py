"""scripts/hq.py is a thin launcher; the code lives in scripts/hq_core.py (imported, so Python reuses its cached
bytecode instead of compiling the whole file on every hq.py call). test_hq is imported first: it points hq at a temp
state dir."""
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import test_hq  # noqa: E402,F401  (sets OPENHQ_STATE before hq is imported)
import hq  # noqa: E402

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
RECIPE = ("scripts/hq.py must stay the thin launcher: the code lives in scripts/hq_core.py. A branch that edits "
          "scripts/hq.py from before the split: `git rebase <the rename commit>` first, then onto main; never resolve "
          "a conflict by restoring the single big file.")


class HqLauncher(unittest.TestCase):
    def test_the_launcher_stays_a_launcher(self):
        src = (SCRIPTS / "hq.py").read_text()
        self.assertLessEqual(len(src.splitlines()), 25, RECIPE)
        self.assertIn("import hq_core", src, RECIPE)
        self.assertNotIn("def ", src, RECIPE)

    def test_import_hq_is_hq_core(self):
        self.assertIs(hq, sys.modules["hq_core"])
        self.assertEqual(Path(hq.__file__).name, "hq_core.py")
        self.assertEqual(hq.HQ_PY, SCRIPTS.resolve() / "hq.py")

    def test_no_child_process_runs_the_module_file_as_a_script(self):
        src = (SCRIPTS / "hq_core.py").read_text()
        self.assertEqual(re.findall(r"str\(Path\(__file__\)(?:\.resolve\(\))?\)", src), [],
                         "spawn hq children with str(HQ_PY): hq_core.py run as a script recompiles the whole file")
        self.assertNotRegex(src, r"execv\([^)]*abspath\(__file__\), \*sys\.argv")

    def test_same_cli_and_exit_codes(self):
        env = {**os.environ, "OPENHQ_DRY_RUN": "1"}
        ok = subprocess.run([sys.executable, str(SCRIPTS / "hq.py"), "--help"], capture_output=True, text=True,
                            env=env, timeout=60)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("usage: hq.py", ok.stdout)
        bad = subprocess.run([sys.executable, str(SCRIPTS / "hq.py"), "no-such-command"], capture_output=True,
                             text=True, env=env, timeout=60)
        self.assertEqual(bad.returncode, 2, bad.stderr)  # argparse: exit 2 as before


if __name__ == "__main__":
    unittest.main()
