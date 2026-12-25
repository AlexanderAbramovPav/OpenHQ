"""Tests for the kit's Hindsight helpers (templates/hindsight: `hs`, rebuild.py) against a stub REST server."""
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[3]
HS_DIR = KIT / "templates" / "hindsight"


def load(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Stub(BaseHTTPRequestHandler):
    """Just enough of Hindsight's /v1/default/banks API: documents, retain, delete, stats, recall, reflect."""
    docs: dict = {}
    calls: list = []
    queued = 0

    def log_message(self, *a):
        pass

    def reply(self, body, code=200):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"null")

    def route(self, method):
        S = type(self)
        path = self.path.split("?")[0]
        S.calls.append((method, path))
        rest = path.split("/v1/default/banks/", 1)[1].split("/", 1)[1] if "/banks/" in path and path.count("/") > 4 else ""
        if path == "/health":
            return self.reply({"status": "healthy"})
        if method == "PUT":
            return self.reply({"bank_id": "b"})
        if method == "GET" and rest == "documents":
            return self.reply({"items": [{"id": i} for i in S.docs], "total": len(S.docs)})
        if method == "POST" and rest == "memories":
            for it in self.body()["items"]:
                S.docs[it["document_id"]] = it
            S.queued = 2
            return self.reply({"success": True})
        if method == "DELETE" and rest.startswith("documents/"):
            from urllib.parse import unquote
            S.docs.pop(unquote(rest[len("documents/"):]), None)
            return self.reply({"success": True})
        if method == "GET" and rest == "stats":
            S.queued = max(0, S.queued - 1)
            return self.reply({"operations_by_status": {"pending": S.queued}, "pending_consolidation": 0,
                               "failed_operations": 0})
        if method == "POST" and rest == "memories/recall":
            return self.reply({"results": [
                {"id": "f1", "type": "world", "text": "Retro moved to Monday", "mentioned_at": "2026-11-02T10:00:00Z",
                 "document_id": "decision:7"},
                {"id": "o1", "type": "observation", "text": "Retros slip when Friday is busy", "source_fact_ids": ["s1"]}],
                "source_facts": {"s1": {"document_id": "timeline:n1a2b3c"}}})
        if method == "POST" and rest == "reflect":
            return self.reply({"text": "Because Fridays were busy.", "based_on": {"memories": [
                {"id": "m1", "document_id": "decision:7"}]}, "usage": {"input_tokens": 10, "output_tokens": 5}})
        return self.reply({"detail": "not found"}, 404)

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PUT(self):
        self.route("PUT")

    def do_DELETE(self):
        self.route("DELETE")


@unittest.skipUnless(HS_DIR.is_dir(), "kit checkout only")
class Hindsight(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.api = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        Stub.docs, Stub.calls, Stub.queued = {}, [], 0
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home, self.cfg, self.state, self.claude = (self.tmp / n for n in ("openhq", "cfg", "state", "claude"))
        for d in (self.home, self.cfg, self.state, self.claude / "projects"):
            d.mkdir(parents=True)
        (self.cfg / "home").write_text(str(self.home))
        (self.cfg / "hindsight.toml").write_text(f'api = "{self.api}"\nbank = "test-bank"\n')
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        last = {"sessions": [
            {"harness": "claude", "id": "s-1", "project": "openhq", "updated": "2026-11-06T09:00:00Z", "title": "retro"},
            {"harness": "codex", "id": "s-2", "project": "other", "updated": "2026-11-06T10:00:00Z", "title": "x"}]}
        show = {s: json.dumps({"window": {"total": 1}, "session": {"messages": [{"role": "assistant", "text": t}]}})
                for s, t in (("s-1", "Decided to move the weekly retro to Monday."), ("s-2", "ok"))}
        (bin_ / "deja").write_text(f"""#!/bin/sh
echo 'deja: re-reading' >&2
case "$1 $2" in "last "*) echo '{json.dumps(last)}' ;; *s-1) echo '{show["s-1"]}' ;; *s-2) echo '{show["s-2"]}' ;; esac
""")
        (bin_ / "deja").chmod(0o755)
        env = {"OPENHQ_CONFIG": str(self.cfg), "OPENHQ_STATE": str(self.state), "CLAUDE_CONFIG_DIR": str(self.claude),
               "PATH": f"{bin_}:{os.environ.get('PATH', '')}", "HS_POLL_S": "0", "HS_CONFIG": "", "HS_API": "", "HS_BANK": ""}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        sys.modules.pop("hindsight_common", None)
        sys.path.insert(0, str(HS_DIR))
        self.addCleanup(sys.path.remove, str(HS_DIR))
        self.rb = load("kit_rebuild", HS_DIR / "rebuild.py")
        self.hs = load("kit_hs", HS_DIR / "hs")
        self.mem = self.rb.project_dir(self.home) / "memory"
        self.mem.mkdir(parents=True)
        (self.mem / "MEMORY.md").write_text("- [retro](retro-day.md)\n")
        (self.mem / "retro-day.md").write_text("---\nname: retro-day\n---\nRetro is on Monday.\n")
        (self.state / "state.json").write_text(json.dumps({
            "decisions": {"7": {"id": 7, "summary": "Move the retro?", "proposal": "Monday", "status": "closed",
                                "opened_ms": 1793000000000}},
            "holds": {"2": {"id": 2, "refs": ["pr:web-app#12"], "reason": "wait for QA", "status": "open"}}}))
        (self.state / "timeline.jsonl").write_text(
            json.dumps({"ts": "2026-11-02T10:00:00+0100", "epoch": 1, "kind": "note", "text": "retro on Monday",
                        "id": "n1a2b3c"}) + "\n" + json.dumps({"ts": "x", "epoch": 2, "kind": "event", "text": "noise"}) + "\n")

    def out(self, fn, *a):
        buf, err = io.StringIO(), io.StringIO()
        with redirect_stdout(buf), redirect_stderr(err):
            try:
                rc = fn(*a)
            except SystemExit as e:
                rc = e.code
        return rc, buf.getvalue() + err.getvalue()

    def test_corpus_takes_every_source_with_a_checkable_id(self):
        docs, counts = self.rb.corpus(self.rb.hc.load_config(), "2d")
        self.assertEqual(counts, {"memory": 1, "decisions": 1, "holds": 1, "timeline": 1, "deja": 1})
        ids = [d["document_id"] for d in docs]
        self.assertEqual(ids[1:], ["decision:7", "hold:H2", "timeline:n1a2b3c", "deja:claude:s-1"])
        self.assertTrue(ids[0].endswith("/memory/retro-day.md"))
        self.assertIn("wait for QA", docs[2]["content"])
        rc, text = self.out(self.rb.main, ["--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn("corpus 5 documents (memory 1, decisions 1, holds 1, timeline 1, deja 1)", text)
        self.assertEqual(Stub.calls, [])  # dry run: no network
        self.assertFalse((self.state / "hindsight" / "rebuild.log").exists())

    def test_sessions_left_unread_are_counted_in_the_log_line(self):
        with mock.patch.object(self.rb, "deja_recaps", return_value=([], 7)), \
                mock.patch.object(self.rb.shutil, "which", return_value="/x/deja"):
            self.assertEqual(self.rb.corpus(self.rb.hc.load_config(), "7d")[1]["deja not read"], 7)

    def test_a_run_without_deja_does_not_move_the_window(self):
        (self.state / "hindsight").mkdir(exist_ok=True)
        log, day = self.state / "hindsight" / "rebuild.log", self.rb.datetime.date.today()
        old, new = day - self.rb.datetime.timedelta(days=5), day - self.rb.datetime.timedelta(days=1)
        good = f"{old} 03:30:00 start: corpus 5 documents (deja 1); deja window 3d\n{old} 03:40:00 done\n"
        log.write_text(good + f"{new} 03:30:00 start: corpus 4 documents (memory 1, deja skipped 1); deja window 3d\n{new} 03:40:00 done\n")
        self.assertEqual(self.rb.default_since(), "7d")
        log.write_text(good + f"{new} 03:30:00 start: corpus 5 documents (deja 1); deja window 3d\n{new} 03:40:00 done\n")
        self.assertEqual(self.rb.default_since(), "3d")

    def test_a_superseded_decision_says_so_in_its_document(self):
        st = json.loads((self.state / "state.json").read_text())
        st["decisions"]["7"]["superseded"] = {"at_ms": 1793100000000, "note": "retro moved to Tuesday", "by": "D8"}
        (self.state / "state.json").write_text(json.dumps(st))
        docs, _ = self.rb.corpus(self.rb.hc.load_config(), "2d")
        body = json.loads(next(d for d in docs if d["document_id"] == "decision:7")["content"])
        self.assertEqual((body["superseded"]["note"], body["superseded"]["by"]), ("retro moved to Tuesday", "D8"))
        self.assertTrue(body["superseded"]["at"])

    def test_an_archived_decision_is_still_a_document(self):
        (self.state / "decisions-archive.jsonl").write_text(json.dumps(
            {"id": 3, "summary": "Pin the release?", "proposal": "pin", "status": "done", "opened_ms": 1792000000000,
             "closed_ms": 1792000000000, "archived_ms": 1793000000000}) + "\n")
        docs, counts = self.rb.corpus(self.rb.hc.load_config(), "2d")
        self.assertEqual(counts["decisions"], 2)
        self.assertIn("Pin the release?", next(d for d in docs if d["document_id"] == "decision:3")["content"])

    def test_rebuild_sends_only_changes_and_deletes_only_gone_memory_files(self):
        rc, text = self.out(self.rb.main, [])
        self.assertEqual(rc, 0, text)
        self.assertIn("retain=5 (new 5, changed 0) deleted=0", text)
        self.assertEqual(len(Stub.docs), 5)
        self.assertRegex((self.state / "hindsight" / "rebuild.log").read_text(), r"\n\d{4}-\d\d-\d\d \d\d:\d\d:\d\d done\n$")
        self.assertIn("index rebuilt 0 h ago", self.rb.hc.index_age())
        rc, text = self.out(self.rb.main, [])
        self.assertIn("retain=0 (new 0, changed 0) deleted=0", text)
        (self.mem / "retro-day.md").write_text("---\nname: retro-day\n---\nRetro is on Tuesday now.\n")
        (self.mem / "gone.md").write_text("old fact")
        self.out(self.rb.main, [])
        (self.mem / "gone.md").unlink()
        (self.state / "state.json").write_text(json.dumps({"decisions": {}, "holds": {}}))  # ledger records never deleted
        rc, text = self.out(self.rb.main, [])
        self.assertEqual(rc, 0, text)
        self.assertIn("deleted=1", text)
        self.assertIn("decision:7", Stub.docs)
        self.assertNotIn("gone.md", " ".join(Stub.docs))
        self.assertIn("Tuesday", next(v["content"] for k, v in Stub.docs.items() if k.endswith("retro-day.md")))
        Stub.docs.clear()  # a server reset: everything goes again, whatever hashes.json says
        rc, text = self.out(self.rb.main, [])
        self.assertIn("retain=3 (new 3", text)  # memory, timeline, deja: the ledger is empty now

    def test_hs_find_and_ask_cite_sources_and_print_the_index_age(self):
        rc, text = self.out(self.hs.main, ["find", "why", "monday"])
        self.assertIsNone(rc)
        self.assertIn("bank test-bank · 2 facts · recall, 0 LLM calls · WARNING: no successful rebuild", text)
        self.assertIn("1. [world, 2026-11-02] Retro moved to Monday\n   doc: decision:7", text)
        self.assertIn("sources: timeline:n1a2b3c", text)
        rc, text = self.out(self.hs.main, ["ask", "why monday"])
        self.assertIn("Because Fridays were busy.", text)
        self.assertIn("based on 1 documents:\n  decision:7", text)
        rc, text = self.out(self.hs.main, ["status"])
        self.assertEqual(rc, 0)
        self.assertIn("· up · bank test-bank", text)

    def test_server_down_is_exit_3_for_hs_and_75_for_the_rebuild(self):
        (self.cfg / "hindsight.toml").write_text('api = "http://127.0.0.1:9"\n')
        rc, text = self.out(self.hs.main, ["find", "x"])
        self.assertEqual(rc, 3)
        self.assertIn("meanwhile use deja and the memory files", text)
        self.assertEqual(self.out(self.hs.main, ["status"])[0], 3)
        rc, text = self.out(self.rb.main, [])
        self.assertEqual(rc, 75)
        self.assertFalse((self.state / "hindsight" / "rebuild.log").exists())


if __name__ == "__main__":
    unittest.main()
