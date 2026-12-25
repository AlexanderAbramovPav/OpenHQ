"""deja_sessions.py: past sessions without `deja recap`, and the check that names a deja command that is gone."""
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hq  # noqa: E402  (sets a scratch state before hq is imported)
from test_hq import hq  # noqa: E402
import deja_sessions as ds  # noqa: E402

KIT = Path(__file__).resolve().parents[3]
STUB = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as f:
    f.write(json.dumps([a, os.environ.get("DEJA_NO_AUTO_INDEX")]) + "\n")
if os.environ.get("STUB_GONE") and os.environ["STUB_GONE"] in a[:2]:
    sys.exit(f"deja: {os.environ['STUB_GONE']} was removed")
S = json.load(open(os.environ["STUB_DATA"]))
if a[0] == "last":
    print("deja: a progress line", file=sys.stderr)
    print(json.dumps({"sessions": [{k: v for k, v in s.items() if k != "said"} for s in S]}))
elif a[0] == "show":
    m = [{"role": r, "text": t} for r, t in next(s for s in S if a[1] == s["harness"] + ":" + s["id"])["said"]]
    o = int(a[a.index("--offset") + 1]) if "--offset" in a else 0
    print(json.dumps({"window": {"total": len(m)}, "session": {"messages": m[o:o + 200]}}))
else:
    print("deja 9.9.9")
'''
MAIN, FORK = "main-1", "fork1"  # a main session has a uuid (dashes), a subagent has none
LINE = "Moved the retro to Monday because nobody reads it on Friday."


def sess(sid, project, when, *said):
    return {"harness": "claude", "id": sid, "project": project, "title": "t", "updated": when, "said": list(said)}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(test_hq.tempfile.mkdtemp())
        self.addCleanup(test_hq.shutil.rmtree, self.dir, True)
        (self.dir / "deja").write_text(STUB)
        (self.dir / "deja").chmod(0o755)
        self.enterContext(mock.patch.dict(os.environ, {
            "PATH": f"{self.dir}:{os.environ['PATH']}", "STUB_LOG": str(self.dir / "log"), "STUB_DATA": str(self.dir / "data"),
            "STUB_GONE": ""}))
        repo = "dev/" + hq.HQ_REPO
        self.data(sess(MAIN, repo, "2026-10-20T15:00:00Z", ("user", "do it"), ("assistant", LINE)),
                  sess(FORK, repo, "2026-10-20T15:30:00Z", ("assistant", "A helper decided something that is long enough here.")),
                  sess("claude-memory-1", repo, "2026-10-20T15:40:00Z", ("assistant", "A memory file is not a session at all.")),
                  sess("bbbbbbbb-1", "dev/web-app", "2026-10-20T15:10:00Z", ("assistant", "Another project decided another thing here.")))

    def data(self, *rows):
        (self.dir / "data").write_text(json.dumps(rows))

    def gone(self, cmd):
        return mock.patch.dict(os.environ, {"STUB_GONE": cmd})


class Recap(Base):
    def test_newest_first_without_memory_files_and_without_an_index_refresh(self):
        got = ds.recap("2d")
        self.assertEqual([s["id"] for s in got["sessions"]], [FORK, "bbbbbbbb-1", MAIN])
        self.assertEqual((got["sessions"][2]["when"], got["sessions"][2]["lines"]), ("2026-10-20T15:00:00Z", [LINE]))
        calls = [json.loads(ln) for ln in (self.dir / "log").read_text().splitlines()]
        self.assertEqual({env for _, env in calls}, {"1"})
        self.assertNotIn("index", [a[0] for a, _ in calls])

    def test_the_cap_counts_what_it_leaves_out(self):
        got = ds.recap("2d", cap=1)
        self.assertEqual(([s["id"] for s in got["sessions"]], got["in_window"], got["read"]), ([FORK], 3, 1))

    def test_a_long_session_is_read_from_its_end(self):
        self.data(sess(MAIN, "p", "2026-10-20T15:00:00Z", *[("assistant", f"Step {i} of a long run, nothing settled yet.")
                                                            for i in range(450)], ("assistant", LINE)))
        self.assertEqual(ds.recap("2d")["sessions"][0]["lines"][0], LINE)

    def test_a_removed_command_is_one_clear_line(self):
        for cmd in ("last", "show"):
            with self.gone(cmd), self.assertRaises(ds.DejaError) as e:
                ds.recap("2d")
            self.assertRegex(str(e.exception), rf"^`deja {cmd}.*` exit 1: deja: {cmd} was removed$")

    def test_which_lines_are_picked_and_what_is_masked(self):
        got = ds.conclusions([
            "I will look at the config file first and then at the tests.",
            "The root cause is the missing lock around the second write. More detail follows here.",
            "<system-reminder>The fix is something the harness wrote, not the agent.</system-reminder>",
            "The missing lock around the second write is the root cause, as I said.", "Done."])
        self.assertEqual(len(got), 1)
        self.assertIn("missing lock around the second write", got[0])
        mail, ip = "@".join(("jane", "example.com")), ".".join("1234")
        self.assertEqual(ds.conclusions([f"Fixed: mail to {mail} from {ip} on db.prod.internal, see /home/jane/x.log now."]),
                         ["Fixed: mail to [email] from [ip] on [host], see ~/x.log now."])


class Check(Base):
    def test_every_command_is_asked_for_and_named_when_it_is_gone(self):
        self.assertIsNone(ds.check())
        for cmd in ds.READS + ds.NAMED:
            with self.gone(cmd):
                line = ds.check() or ""
            self.assertIn(f"{cmd} was removed", line)
            self.assertNotIn("\n", line)

    def test_a_slow_deja_is_not_called_a_missing_command(self):
        with mock.patch.object(ds.subprocess, "run", side_effect=ds.subprocess.TimeoutExpired("deja", 20)):
            line = ds.check()
        self.assertIn("too slow for OpenHQ: `deja last` gave no answer in 20 s", line)
        self.assertIn("Run `deja index` once", line)
        self.assertNotIn("lacks", line)

    def test_a_deja_without_help_for_single_commands_is_no_fault(self):
        with self.gone("help"):
            self.assertIsNone(ds.check())
            self.data()
            self.assertIsNone(ds.check())

    def test_a_missing_field_is_a_fault_and_an_empty_index_is_not(self):
        self.data({"harness": "claude", "id": MAIN, "project": "p"})
        self.assertIn("`deja last --json` has no field updated", ds.check())
        self.data()
        self.assertIsNone(ds.check())

    @unittest.skipUnless((KIT / "templates" / "claude").is_dir(), "kit checkout only")
    def test_every_deja_command_in_code_and_agent_texts_is_covered(self):
        used = set()
        for f in [*(KIT / "templates").rglob("*.py"), *(KIT / "skills").glob("*/scripts/*.py")]:
            used |= set(re.findall(r'\["deja", "([a-z]+)"', f.read_text()))
        for f in [*(KIT / "templates").rglob("*.md"), *(KIT / "skills").rglob("*.md")]:
            used |= set(re.findall(r"(?m)(?:^|`)deja ([a-z]+)\b", f.read_text()))
        self.assertLessEqual({"handoff", "show", "index"}, used)
        self.assertLessEqual(used, set(ds.READS + ds.NAMED))


class Hq(Base):
    def test_recall_shows_the_hq_sessions_only(self):
        self.assertEqual(hq.deja_recall_lines(), ["## deja: what HQ sessions concluded (2 days)", "- 10-20 15:00Z " + LINE])

    def test_a_missing_deja_part_survives_the_size_cap(self):
        with self.gone("last"):
            lines = hq.deja_recall_lines()
        self.assertEqual(len(lines), 1)
        self.assertIn("## WARNING: no deja part in this recall: `deja last` exit 1", lines[0])
        self.assertIn(lines[0], hq.recall_cap(["# head", "## Timeline", *["- row " + "x" * 90] * 200, *lines], 9_000))

    def test_the_daily_monitor_names_a_broken_deja_and_follows_the_switch(self):
        self.assertIn("deja", hq.MONITOR_DAILY)
        self.assertEqual(hq.check_deja({"policy": {}})[0], [])
        with self.gone("handoff"), mock.patch.object(hq, "load_policy", return_value={}):
            found, _ = hq.MONITOR_FUNCS["deja"]({"policy": {}})
            self.assertEqual([(f["level"], f["check"]) for f in found], [("insight", "deja")])
            self.assertIn("handoff was removed", found[0]["text"])
        with self.gone("last"), mock.patch.object(hq, "load_policy", return_value={"integrations": {"deja": False}}):
            self.assertEqual(hq.check_deja({})[0], [])
        with mock.patch.object(hq.shutil, "which", return_value=None):
            for policy, n in (({}, 0), ({"integrations": {"deja": True}}, 1)):
                with mock.patch.object(hq, "load_policy", return_value=policy):
                    self.assertEqual(len(hq.check_deja({})[0]), n)


if __name__ == "__main__":
    unittest.main()
