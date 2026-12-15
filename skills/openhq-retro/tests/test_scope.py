"""Tests for the retro's scope.py on synthetic Claude Code transcripts: python3 -m unittest discover -s tests"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scope  # noqa: E402


def rec(**kw):
    return json.dumps(kw)


class ScopeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.claude = self.tmp / "claude"
        self.cfg = self.tmp / "cfg"
        self.cfg.mkdir()
        env = {"CLAUDE_CONFIG_DIR": str(self.claude), "OPENHQ_CONFIG": str(self.cfg)}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(scope, "CONFIG", self.cfg),
                  mock.patch.object(scope, "HOME", self.home)):
            p.start()
            self.addCleanup(p.stop)
        (self.cfg / "home").write_text(f"{self.home}/openhq\n")

    def transcript(self, cwd, sid, lines):
        d = self.claude / "projects" / scope.encode(cwd)
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{sid}.jsonl"
        f.write_text("\n".join([rec(type="system", cwd=cwd, timestamp="2026-11-02T08:00:00Z")] + lines) + "\n")
        return f

    def run_cli(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            scope.main(list(argv))
        return buf.getvalue()

    def test_default_domains_split_hq_home_from_everything_else(self):
        self.transcript(f"{self.home}/openhq", "s-hq", [])
        self.transcript(f"{self.home}/openhq-old", "s-other", [])  # a prefix is not the folder
        self.transcript(f"{self.home}/Dev/app", "s-app", [])
        rows = [json.loads(l) for l in self.run_cli("sessions", "--since", "1d").splitlines()]
        self.assertEqual({r["id"]: r["domain"] for r in rows}, {"s-hq": "hq", "s-other": "projects", "s-app": "projects"})
        hq = [json.loads(l)["id"] for l in self.run_cli("sessions", "--domain", "hq", "--since", "1d").splitlines()]
        self.assertEqual(hq, ["s-hq"])
        self.assertEqual(self.run_cli("sessions", "--since", "1d", "--exclude", "s-").strip(), "")

    def test_configured_domains_win_and_a_star_takes_the_rest(self):
        (self.cfg / "retro.toml").write_text(f'[domains.web]\npaths = ["{self.home}/Dev/web"]\n'
                                             '[domains.rest]\npaths = ["*"]\n')
        self.transcript(f"{self.home}/Dev/web/sub", "s-web", [])
        self.transcript(f"{self.home}/Dev/api", "s-api", [])
        rows = {json.loads(l)["id"]: json.loads(l)["domain"] for l in self.run_cli("sessions", "--since", "1d").splitlines()}
        self.assertEqual(rows, {"s-web": "web", "s-api": "rest"})
        with self.assertRaises(SystemExit):
            self.run_cli("sessions", "--domain", "nope")

    def test_messages_keep_mid_turn_ones_and_drop_relays(self):
        f = self.transcript(f"{self.home}/Dev/app", "s1", [
            rec(type="user", timestamp="2026-11-02T08:01:00Z", message={"content": "fix the login"}),
            rec(type="user", timestamp="2026-11-02T08:02:00Z", message={"content": "[from OpenHQ] Task T1: read it"}),
            rec(type="attachment", timestamp="2026-11-02T08:03:00Z",
                attachment={"type": "queued_command", "prompt": "also the logout", "origin": {"kind": "human"}}),
            rec(type="user", timestamp="2026-11-02T08:04:00Z",
                message={"content": [{"type": "tool_result", "tool_use_id": "x", "content": "ok"}]}),
        ])
        got = [(m["via"], m["text"]) for m in scope.user_messages(f)]
        self.assertEqual(got, [("typed", "fix the login"), ("mid-turn", "also the logout")])
        self.assertEqual(len(scope.user_messages(f, everything=True)), 3)
        self.assertEqual(len(scope.user_messages(f, since="2026-11-02T08:02")), 1)

    def test_generated_reviews_and_text_block_prompts(self):
        f = self.transcript(f"{self.home}/Dev/app", "s1", [
            rec(type="user", message={"content": "[HQ brief review] fix it"}),
            rec(type="attachment", attachment={"type": "queued_command", "humanTurn": True,
                                              "prompt": [{"type": "text", "text": "also check the docs"}]})])
        self.assertEqual([m["text"] for m in scope.user_messages(f)], ["also check the docs"])

    def test_stats_count_tools_errors_denials_and_tokens(self):
        use = lambda i, n: {"type": "tool_use", "id": i, "name": n, "input": {}}
        res = lambda i, body, err=True: {"type": "tool_result", "tool_use_id": i, "content": body, "is_error": err}
        self.transcript(f"{self.home}/Dev/app", "s1", [
            rec(type="assistant", message={"content": [use("a", "Bash"), use("b", "Bash"), use("c", "Edit")],
                                           "usage": {"input_tokens": 10, "output_tokens": 5}}),
            rec(type="user", message={"content": [res("a", "exit 1: no such file"),
                                                  res("b", "The user doesn't want to proceed with this tool use."),
                                                  res("c", "ok", err=False)]}),
        ])
        st = json.loads(self.run_cli("stats", "--since", "1d"))
        self.assertEqual((st["sessions"], st["tools"], st["tool_errors"], st["denied"]),
                         (1, {"Bash": 2, "Edit": 1}, {"Bash": 1}, 1))
        self.assertEqual((st["tokens"]["input"], st["tokens"]["output"], st["turns"]), (10, 5, 1))

    def test_a_reply_split_into_records_counts_once_and_junk_lines_are_skipped(self):
        use = lambda i, n: {"type": "tool_use", "id": i, "name": n, "input": {}}
        usage = {"input_tokens": 100, "output_tokens": 7}
        f = self.transcript(f"{self.home}/Dev/app", "s1", [
            rec(type="assistant", message={"id": "m1", "content": [{"type": "text", "text": "hi"}], "usage": usage}),
            rec(type="assistant", message={"id": "m1", "content": [use("a", "Bash")], "usage": usage}),
            rec(type="assistant", message={"id": "m1", "content": [use("b", "Read")], "usage": usage}),
            "[1, 2]", '"a string"', "null", "{broken",
            rec(type="assistant", message="not a dict"),
            rec(type="user", message={"content": "fix it"}),
        ])
        st = scope.session_stats(f)
        self.assertEqual((st["tokens"]["input"], st["tokens"]["output"], st["turns"]), (100, 7, 1))
        self.assertEqual(st["tools"], {"Bash": 1, "Read": 1})
        self.assertEqual([m["text"] for m in scope.user_messages(f)], ["fix it"])

    def test_since_is_validated(self):
        with self.assertRaises(SystemExit):
            scope.parse_since("last week")
        self.assertLess(scope.parse_since("2w"), scope.parse_since("1d"))
        self.assertLess(scope.parse_since("2026-01-01"), scope.parse_since("1d"))
        with self.assertRaises(SystemExit):
            scope.parse_since("2026-13-01")


if __name__ == "__main__":
    unittest.main()
