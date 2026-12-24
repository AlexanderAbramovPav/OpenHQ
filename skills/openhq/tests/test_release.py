"""Release contracts. All installs, policy files and corpora here are synthetic."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import test_hq
import hq
import hq_domain


class Domains(test_hq.TempState):
    def setUp(self):
        super().setUp()
        self.root = self.tmp.resolve() / "work"
        self.cfg = self.root / ".config/openhq"
        self.cfg.mkdir(parents=True)
        self.home = self.root / "openhq"
        self.home.mkdir()
        (self.cfg / "domain").write_text("work\n")
        (self.cfg / "home").write_text(str(self.home))
        self.policy = self.home / "policy.toml"
        self.policy.write_text('[repo.openhq]\ndomain="work"\n[repo.app]\ndomain="work"\n')
        self.other = self.root.parent / "personal"
        self.other.mkdir()
        self.env = {"HOME": str(self.root), "PATH": os.environ["PATH"], "OPENHQ_DOMAIN": "work"}
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.scope = hq_domain.load()

    def test_domain_pin_session_and_repo_must_agree(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            for key, value in [("OPENHQ_DOMAIN", "personal"), ("OPENHQ_STATE", str(self.other)),
                               ("OPENHQ_MEMORY_DIRS", f"{self.root}:{self.other}"),
                               ("OPENHQ_POLICY", str(self.other / "policy.toml")),
                               ("CLAUDE_CONFIG_DIR", str(self.other))]:
                with mock.patch.dict(os.environ, {key: value}), self.assertRaises(hq_domain.Denied):
                    hq_domain.load()
            for row in ['domain="personal"', 'autonomy="approve"']:
                self.policy.write_text('[repo.openhq]\ndomain="work"\n[repo.app]\n' + row)
                with self.assertRaises(hq_domain.Denied):
                    hq_domain.load()
            (self.cfg / "domain").unlink()
            with self.assertRaises(hq_domain.Denied):
                hq_domain.load()
            del os.environ["OPENHQ_DOMAIN"]
            self.assertIsNone(hq_domain.load())
            with self.assertRaises(hq_domain.Denied):
                hq_domain.load(required=True)

    def test_refuse_unregistered_or_foreign_orca_worktree(self):
        self.scope.worktrees([{"repo": "app", "path": str(self.root / "app")}])
        for repo, path in [("other", self.root), ("app", self.other), (None, self.root)]:
            with self.assertRaises(hq_domain.Denied):
                self.scope.worktrees([{"repo": repo, "path": str(path)}])

    def test_hook_denies_traversal_glob_symlink_and_incomplete_inputs(self):
        (self.root / "bridge").symlink_to(self.other)
        for name, data, ok in [("Read", {"file_path": "memory/notes.md"}, True),
                               ("Read", {"file_path": "../personal/report"}, False),
                               ("Read", {"file_path": "~/bridge/note"}, False),
                               ("Grep", {"path": "bridge"}, False),
                               ("Glob", {"pattern": "../../*"}, False),
                               ("Glob", {"pattern": "**/*.md"}, True), ("Read", {}, False)]:
            event = {"cwd": str(self.root), "tool_name": name, "tool_input": data}
            proc = subprocess.run([sys.executable, hq_domain.__file__, "--required"], input=json.dumps(event),
                                  text=True, capture_output=True, env=self.env, check=True)
            if ok:
                self.assertEqual(proc.stdout, "")
            else:
                self.assertEqual(json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_python_reader_cannot_open_another_corpus(self):
        for folder in ("memory", "knowledge", "transcripts", "recall", "reports", "state"):
            (self.other / folder).write_text("private")
            (self.root / folder).symlink_to(self.other / folder)
        code = """
import hq_domain, sys
scope = hq_domain.load(required=True)
sys.addaudithook(scope.audit)
assert scope.hq.joinpath('policy.toml').read_text()
for name in 'memory knowledge transcripts recall reports state'.split():
    try:
        (scope.root / name).read_text()
    except PermissionError:
        continue
    raise AssertionError(name)
"""
        subprocess.run([sys.executable, "-c", code], cwd=Path(hq_domain.__file__).parent, env=self.env, check=True)

    def test_worker_settings_keep_guard_and_bind_domain(self):
        guard = self.root / "test.json"
        guard.write_text('{"permissions":{"deny":["Edit"]}}')
        with mock.patch.object(hq, "DOMAIN", self.scope):
            path, info = hq.agent_settings(guard, "app", "scout", {})
            data = json.loads(path.read_text())
            self.assertEqual(info["domain"], "work")
            self.assertEqual(data["env"]["OPENHQ_DOMAIN"], "work")
            self.assertEqual(data["permissions"]["deny"], ["Edit"])
            self.assertIn("--required", data["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
            with self.assertRaises(hq_domain.Denied):
                hq.agent_settings(guard, "unknown", "ship", {})


class Contracts(test_hq.TempState):
    def run_cmd(self, *args):
        ns = hq.build_parser().parse_args(args)
        return test_hq.io_capture(lambda: ns.fn(ns))

    def test_structured_rules_replaced_then_retired(self):
        for old, quote in [(None, "first"), ("R1", "second")]:
            self.run_cmd("note", "--rule", "--permanent", "--quote", quote, "--text", "review before release",
                         "--repo", "app", "--rule-home", "review.md", *(["--supersedes", old] if old else []))
        rule, = json.loads(self.run_cmd("rules", "--active", "--json"))
        self.assertEqual((rule["id"], rule["quote"], rule["scope"], rule["home"]), ("R2", "second", "app", "review.md"))
        self.run_cmd("note", "--supersedes", "R2", "--text", "retired at owner's request")
        self.assertEqual(hq.active_rules(), [])
        self.run_cmd("note", "--rule", "--text", "third")
        self.assertEqual(hq.active_rules()[0]["id"], "R3")

    def test_full_session_context_even_when_preview_overflows(self):
        for i in range(55):
            hq.timeline("verify " * 20 + f"end-{i}!", kind="note", extra={"rule": True})
        with mock.patch.object(hq, "hook_payload", return_value={"source": "compact"}), \
                mock.patch.object(hq, "compact_scope", return_value="hq"):
            output = json.loads(self.run_cmd("hook-rules-start", "--compact-full"))["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "SessionStart")
        text = output["additionalContext"]
        self.assertLessEqual(len(text), 10_000)  # over it Claude Code keeps a 2,000-character preview
        self.assertEqual([i for i in range(1, 56) if f"R{i} " not in text and f"R{i}]" not in text], [], text[:600])
        self.assertIn("compact-full (55)", text)
        self.assertIn("rules --active --full", text)
        self.assertEqual(hq.rules_in_summary("R11", [{"id": "R1", "text": "first"}])["lost"], ["R1"])

    def test_each_next_requires_a_valid_route_and_preserves_later_followups(self):
        t = {"id": "T1", "status": "reported", "next_rule": True, "shape": "ship"}
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T1": t}, "followups": {
            "2": {"id": 2, "key": "t1-verify", "status": "open"}}}))
        hq.REPORTS_DIR.mkdir()
        report = "NEXT: fix\nNEXT: measure\nNEXT (replaces NEXT 1): fixed\nREUSE: see test\n"
        (hq.REPORTS_DIR / "T1.md").write_text(report)
        args = ["task", "close", "--id", "T1", "--next", "none:fixed in this branch"]
        for extra in [[], ["--next", "task:T9"]]:
            with self.assertRaises(SystemExit):
                self.run_cmd(*args, *extra)
            self.assertEqual(hq.load_state()["tasks"]["T1"]["status"], "reported")
        self.assertIn("REUSE: see test", self.run_cmd(*args, "--next", "followup:F2"))
        self.assertEqual(hq.load_state()["followups"]["2"]["status"], "open")
        self.assertEqual(hq.load_state()["tasks"]["T1"]["next_routes"][1], "followup:F2")

    def test_final_reply_adds_only_missing_steps(self):
        message = "NEXT: same\nNEXT: additional\n```\nNEXT: example\n```\nHQ-RESULT: done — evidence"
        t = {"id": "T1", "next_rule": True, "reply_steps": hq.reply_steps(message)}
        hq.REPORTS_DIR.mkdir()
        (hq.REPORTS_DIR / "T1.md").write_text("NEXT: same\n")
        self.assertEqual(hq.task_steps(t), ["same", "additional"])
        self.assertEqual(hq.task_close_cmd(t).count("--next"), 2)
        self.assertIn("NEXT 2 (reply): additional", hq.report_digest(t))

    def test_mirrors_are_full_and_refreshable(self):
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T1": {"id": "T1", "status": "running", "title": "test"}}}))
        self.run_cmd("asks", "--write-files", "--changed")
        self.assertIn("T1", (self.tmp / "queue.md").read_text())
        self.assertEqual((self.tmp / "owner-questions.md").read_text().strip(), self.run_cmd("asks").strip())

    def test_card_on_start_and_resume(self):
        policy = {"repo": {"app": {"process": {"merger": "lead"}}}}
        self.assertFalse(hq.policy_problems(policy))
        t = dict(id="T1", title="check", repo="app", shape="ship", task="fix", done="passes", deliver="local")
        with mock.patch.object(hq, "load_policy", return_value=policy):
            for text in [hq.task_brief(t), hq.task_recall_text({}, t)]:
                self.assertIn("merger: lead", text)


class Planning(unittest.TestCase):
    def setUp(self):
        import tomllib
        import plan_queue
        self.plan = plan_queue.plan
        self.data = tomllib.loads((test_hq._KIT / "templates/queue.example.toml").read_text())

    def test_batch_and_fallback(self):
        row, = self.plan(self.data)
        self.assertEqual((row["ids"], row["pool"], row["agent_hours"]), (["A", "B"], "secondary", 0.75))
        self.assertEqual((row["share_5h"], row["share_week"]), (3, 0.45))
        self.data["pool"]["secondary"]["used_week"] = 90
        self.assertEqual(self.plan(self.data)[0]["status"], "hold")

    def test_p1_runs_alone_and_reserves_capacity_first(self):
        self.data["pool"]["primary"]["used_5h"] = 87
        self.data["items"][1].update(priority="P1", critical=True)
        a, b = self.plan(self.data)
        self.assertEqual((a["ids"], a["pool"], b["pool"]), (["B"], "primary", "secondary"))

    def test_unknown_criticality_and_negative_usage(self):
        del self.data["items"][1]["critical"]
        self.assertEqual(self.plan(self.data)[0]["status"], "hold")
        self.data["pool"]["primary"]["used_week"] = -1
        with self.assertRaises(ValueError):
            self.plan(self.data)


class Operations(test_hq.TempState):
    def setUp(self):
        super().setUp()
        self.now = test_hq.NOW
        self.day = hq.hq_ops.DAY
        self.policy = {}
        self.enterContext(mock.patch.dict(hq._clock, now=self.now))
        self.enterContext(mock.patch.object(hq, "load_policy", return_value=self.policy))

    def cmd(self, *args):
        ns = hq.build_parser().parse_args(args)
        return test_hq.io_capture(lambda: ns.fn(ns))

    def add(self, *args):
        return json.loads(self.cmd("queue", "add", "--repo", "app", "--text", "fix fixture",
                                   "--owner-quote", "yes, queue this", *args))

    def test_aging_one_decision_grace_and_drop_log(self):
        with self.assertRaises(SystemExit):
            self.cmd("queue", "add", "--repo", "app", "--text", "unapproved")
        self.add()
        hq.housekeeping(self.now + 13 * self.day)
        self.assertNotIn("decisions", hq.load_state())
        hq.housekeeping(self.now + 14 * self.day)
        hq.housekeeping(self.now + 15 * self.day)
        self.assertEqual(len(hq.load_state()["decisions"]), 1)
        self.assertIn("keep / drop / do now", self.cmd("asks"))
        hq.housekeeping(self.now + 21 * self.day)
        self.assertEqual(hq.load_state()["backlog"]["Q1"]["status"], "dropped")
        self.assertEqual(hq.read_log_rows()[-1]["action"], "queue_drop")

    def test_explicit_queue_choices_and_answer_protection(self):
        self.policy["queue"] = {"age_days": 1, "grace_days": 2}
        for _ in range(3):
            self.add()
        hq.housekeeping(self.now + self.day)
        with hq.locked_state() as st:
            st["decisions"]["3"]["answered_ms"] = self.now + self.day
        for key, choice in (("Q1", "keep"), ("Q2", "now")):
            self.cmd("queue", choice, "--id", key, "--owner-quote", choice)
        st = hq.load_state()
        self.assertEqual(st["backlog"]["Q1"]["status"], "waiting")
        self.assertEqual(st["backlog"]["Q2"]["priority"], "P1")
        hq.housekeeping(self.now + 4 * self.day)
        self.assertEqual(hq.load_state()["backlog"]["Q3"]["status"], "review")

    def test_pause_resume_and_expiry(self):
        self.add("--user-asked")
        with hq.locked_state() as st:
            st["tasks"] = {"T1": dict(id="T1", status="running", repo="other", handle="a")}
        self.assertIn("PAUSED", self.cmd("pause", "--reason", "maintenance"))
        state = hq.load_state()
        relay, = state["thread_queue"].values()
        self.assertIn("current step", relay["line"])
        self.assertEqual(hq.schedule_items(state, self.now), ([], {}))
        self.assertEqual(hq.schedule_launches(state, self.now, local=True), [])
        self.assertFalse(json.loads(self.cmd("queue", "list"))["batches"])
        with self.assertRaisesRegex(SystemExit, "PAUSED"):
            hq.cmd_start(None)
        with self.assertRaisesRegex(SystemExit, "PAUSED"):
            hq.cmd_schedule_run(None)
        for output in (self.cmd("asks"), self.cmd("recall")):
            self.assertIn("PAUSED", output)
        snap = test_hq.snapshot(state={"pause": state["pause"]})
        for output in (hq.brief(snap), hq.cycle(snap)):
            self.assertIn("PAUSED", output)
        self.cmd("resume")
        self.assertFalse(hq.load_state()["thread_queue"])
        self.assertTrue(json.loads(self.cmd("queue", "list"))["batches"])
        self.cmd("pause", "--until", "2030-01-01")
        hq.housekeeping(hq.parse_when("2030-01-01"))
        self.assertNotIn("pause", hq.load_state())

    def test_watcher_dispatches_on_gate_reset(self):
        usage = self.tmp / "usage.json"
        config = self.tmp / "routes.toml"
        example = (test_hq._KIT / "templates/queue.example.toml").read_text()
        config.write_text(example.replace("[pool.primary]", f'[pool.primary]\nusage_file = "{usage}"'))
        self.policy["queue"] = {"routes_file": str(config)}
        self.add("--user-asked", "--hours", "1")
        for value, count in ((90, 0), (0, 1)):
            usage.write_text(json.dumps(dict(used_5h=value, used_week=50)))
            os.utime(usage, (self.now / 1000, self.now / 1000))
            snap = test_hq.snapshot(state=hq.load_state(), policy=self.policy)
            fires = [it for it in snap["attention"] if it["key"].startswith("queue:")]
            self.assertEqual(len(fires), count)
        self.assertEqual(fires[0]["evidence"]["pool"], "primary")

    def test_rule_measurements_and_single_unclear_ask(self):
        import time
        for gate in ("send", "start", "guard", "unseen"):
            self.cmd("note", "--rule", "--gate", gate, "--text", "verify " + gate)
        for gate, extra in [("send", {"refused": "denied"}), ("start", {"refused": "error", "false_positive": True}),
                            ("guard", {})]:
            hq.log_action(dict(action=gate, ts=time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.now / 1000)),
                               **extra))
        self.cmd("note", "--correction", "--about", "R3", "--text", "wrong again")
        self.assertEqual(hq.read_timeline(10)[0]["measure_ms"], self.now + 7 * self.day)
        hq.housekeeping(self.now + 6 * self.day)
        self.assertFalse(hq.load_state()["measurements"])
        for day in (7, 8):
            hq.housekeeping(self.now + day * self.day)
        state = hq.load_state()
        self.assertEqual([state["measurements"][f"R{i}"]["verdict"] for i in range(1, 5)],
                         ["helped", "hurt", "none", "unclear"])
        self.assertEqual(len(state["decisions"]), 1)
        self.assertIn("propose retiring", hq.timeline_file().read_text())

    def test_cost_transcript_and_login_delta_in_result_and_brief(self):
        usage = self.tmp / "usage.json"
        self.policy["monitor"] = {"usage_file": str(usage)}
        def sample(n):
            usage.write_text(json.dumps({"seven_day": {"utilization": n}, "five_hour": {"used_percentage": n * 2}}))
            ts = self.now / 1000 - 20 + n
            os.utime(usage, (ts, ts))
            return hq.login_sample("default")
        t = dict(id="T1", title="fix", path="/app", status="reported", created_ms=self.now - 10000,
                 result_ms=self.now - 1000, repo="app", shape="ship", usage_start=sample(10))
        sample(12)
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T1": t}}))
        folder = self.tmp / "-app"
        folder.mkdir()
        (folder / "test.jsonl").write_text(test_hq.TaskUsage.rec("a", self.now, 17))
        with mock.patch.object(hq, "CLAUDE_PROJECTS", self.tmp):
            out = self.cmd("task", "close", "--id", "T1", "--agent-hours", "0.25", "--human-wait-hours", "1")
        stats = json.loads(self.cmd("queue", "estimates", "--repo", "app"))["ship"]
        self.assertEqual(stats["hours"]["p80"], 0.25)
        self.assertEqual(stats["human_wait_hours"]["median"], 1)
        result = hq.load_state()["tasks"]["T1"]
        self.assertEqual(result["cost"], {"tokens": 20, "week": 2, "5h": 4})
        self.assertEqual(result["phase_ms"], {"execution": 9000, "handoff": 1000})
        for text in (out, self.cmd("asks"), self.cmd("recall")):
            self.assertIn("20 tokens", text)
            self.assertIn("week login +2%", text)
        self.assertEqual(hq.hq_ops.cost(t, None, [], sample(1)), {})

    def test_pasted_answer_is_data_and_restored_in_full(self):
        import io
        msg = "go 7\n" + "detail " * 1200
        data = {"prompt": msg, "cwd": str(self.tmp), "provenance": "pasted"}
        d = dict(id=7, status="open", summary="merge PR", proposal="merge the change")
        hq.STATE_FILE.write_text(json.dumps({"decisions": {"7": d}}))
        with mock.patch.object(hq, "HQ_HOME", self.tmp), mock.patch("sys.stdin", io.StringIO(json.dumps(data))):
            self.cmd("hook-prompt")
        d = hq.load_state()["decisions"]["7"]
        self.assertEqual(d["answered_origin"], "pasted")
        self.assertIn("direct owner", hq.decision_close_refusal(d, "done", "go 7", None))
        with mock.patch.object(hq, "hook_payload", return_value={"source": "compact"}), \
                mock.patch.object(hq, "compact_scope", return_value="hq"):
            context = json.loads(self.cmd("hook-rules-start", "--compact-full"))["hookSpecificOutput"]
        self.assertIn("[pasted] " + msg, context["additionalContext"])

    def test_batch_wait_big_feature_and_observed_estimates(self):
        import plan_queue
        import tomllib
        data = tomllib.loads((test_hq._KIT / "templates/queue.example.toml").read_text())
        data["running"] = [dict(id="T4", repo="repo-a", lane="later", route="strong")]
        self.assertEqual(plan_queue.plan(data)[0]["status"], "filling")
        data["items"][0]["waited"] = 30
        self.assertEqual(plan_queue.plan(data)[0]["task"], "T4")
        data["items"][0]["big"] = True
        self.assertEqual(len(plan_queue.plan(data)), 2)
        samples = [dict(repo="r", kind="fix", hours=i, share_week=i / 2) for i in range(1, 6)]
        est = plan_queue.estimates(samples, "r", "fix")
        self.assertEqual(est["hours"], dict(n=5, median=3, p80=4))
        self.assertEqual(est["share_week"]["p80"], 2)
        self.assertNotIn("human_wait_hours", est)

    def test_gate_observation_and_resolution(self):
        import hq_pipe_guard
        self.assertIsNotNone(hq_pipe_guard.refusal("openhq queue add --text a | head"))
        self.cmd("note", "--gate", "check", "--gate-event", "false-positive", "--text", "rejection on clean sample")
        self.assertTrue(hq.read_log_rows()[-1]["false_positive"])
        self.cmd("note", "--rule", "--text", "check the file")
        hq.housekeeping(self.now + 8 * self.day)
        self.cmd("note", "--verdict", "none", "--about", "R1")
        self.assertEqual(hq.load_state()["decisions"]["1"]["status"], "done")

    def test_pause_instruction_waits_for_idle_and_suppresses_other_relays(self):
        with hq.locked_state() as st:
            st["tasks"] = {"T1": dict(id="T1", status="running", repo="app", handle="a")}
            st["thread_queue"] = {"work": dict(kind="relay", task="T1", handle="a", status="queued",
                                                queued_ms=self.now, line="start another step")}
        self.cmd("pause")
        calls = []
        def sender(args):
            calls.append(args.text)
            return 0, {}
        with mock.patch.object(hq, "now_ms", return_value=self.now + self.day):
            hq.thread_deliver({}, sender=sender, rows={"a": {"state": "working"}})
            self.assertFalse(calls)
            hq.thread_deliver({}, sender=sender, rows={"a": {"state": "done"}})
        self.assertEqual(len(calls), 1)
        self.assertIn("PAUSED", calls[0])
        self.assertNotIn("reference", calls[0])
        self.assertNotIn("another step", calls[0])
        self.assertEqual(hq.load_state()["thread_queue"]["work"]["status"], "queued")

    def test_superseded_rule_clears_its_unanswered_review(self):
        self.cmd("note", "--rule", "--text", "first")
        hq.housekeeping(self.now + 8 * self.day)
        self.cmd("note", "--supersedes", "R1", "--text", "retired")
        hq.housekeeping(self.now + 9 * self.day)
        self.assertEqual(hq.load_state()["decisions"]["1"]["status"], "obsolete")
