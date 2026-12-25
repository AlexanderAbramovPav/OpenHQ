"""templates/server-watch: when an alarm goes out, and that it goes out once."""
import importlib.util
import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

DIR = Path(__file__).resolve().parents[3] / "templates" / "server-watch"
CONF = {"name": "a", "fails": 3, "send": {"command": ["true"]}, "checks": [
    {"name": "b", "tcp": "b:1"}, {"name": "shop", "http": "http://b/", "needs": "b", "means": "No orders."}]}


@unittest.skipUnless(DIR.is_dir(), "kit checkout only")
class ServerWatch(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("server_watch", DIR / "server-watch.py")
        self.sw = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.sw)
        self.state, self.sent, self.accept = {}, [], True

    def send(self, text):
        if self.accept:
            self.sent.append(text)
        return self.accept

    def looks(self, *rounds, start=0):
        for i, bad in enumerate(rounds, start):
            self.sw.round_once(CONF, self.state, i * 120, self.send, lambda: None,
                               probe=lambda c: "does not answer" if c["name"] in bad else None)

    def test_one_alarm_after_three_looks_and_one_all_clear(self):
        self.looks({"shop"}, {"shop"})
        self.assertEqual(self.sent, [])
        self.looks({"shop"}, {"shop"}, {"shop"}, start=2)
        self.assertEqual(self.sent, ["ALARM a: shop does not answer, for 4 min. No orders."])
        self.looks(set(), set(), set(), start=5)
        self.assertEqual(self.sent[1:], ["OK a: shop works again after 12 min."])

    def test_a_short_gap_says_nothing_and_a_dead_server_is_one_message(self):
        self.looks({"shop"}, {"shop"}, set(), {"shop"}, {"shop"})
        self.assertEqual(self.sent, [])
        self.looks(*[{"b", "shop"}] * 5)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("a: b does not answer", self.sent[0])

    def test_an_unsent_alarm_is_tried_again(self):
        self.accept = False
        self.looks(*[{"b"}] * 4)
        self.accept = True
        self.looks({"b"}, {"b"}, start=4)
        self.assertEqual(len(self.sent), 1)

    def test_the_example_config_is_valid_and_bad_ones_are_named(self):
        self.assertEqual(self.sw.config_problems(json.loads((DIR / "server-watch.example.json").read_text())), [])
        for bad in ({}, {**CONF, "send": {}}, {**CONF, "checks": [{"name": "x"}]},
                    {**CONF, "checks": [{"name": "x", "tcp": "a:1", "needs": "later"}]}):
            self.assertTrue(self.sw.config_problems(bad), bad)

    def test_a_real_run_against_a_local_server(self):
        got = []

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == "/ok" else 500)
                self.end_headers()
                self.wfile.write(b"all fine")

            def do_POST(self):
                got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base, tmp = "http://127.0.0.1:%d" % srv.server_port, Path(tempfile.mkdtemp())
        (tmp / "hook").write_text(base + "/secret-hook\n")
        (tmp / "c.json").write_text(json.dumps({"name": "a", "fails": 1, "send": {"webhook_file": str(tmp / "hook")}, "checks": [
            {"name": "good", "http": base + "/ok", "contains": "fine"}, {"name": "port", "tcp": base[7:]},
            {"name": "bad", "http": base + "/no"}, {"name": "disk", "disk": "/", "max_percent": 100}]}))
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            args = ["--config", str(tmp / "c.json"), "--state", str(tmp / "st" / "s.json")]
            self.assertEqual([self.sw.main([*args, "--test"]), self.sw.main(args), self.sw.main(args)], [0, 0, 0])
        self.assertEqual(len(got), 2)
        self.assertIn("TEST a", got[0]["text"])
        self.assertIn("bad answers with status 500", got[1]["text"])
        self.assertNotIn("secret-hook", out.getvalue())


if __name__ == "__main__":
    unittest.main()
