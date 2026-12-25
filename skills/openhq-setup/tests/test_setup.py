"""Tests for the setup wizard engine: python3 -m unittest discover -s tests"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
KIT = HERE.parents[2]
sys.path.insert(0, str(HERE.parent / "scripts"))
import setup  # noqa: E402

TEMPLATE = KIT / "templates" / "home" / "policy.toml"


class SetKey(unittest.TestCase):
    def test_replace_uncomment_insert_append(self):
        t = '[owner]\nlanguage = "xx"   # English\n\n[default]\n# merge_own = false   # true: ships itself\n'
        t = setup.set_key(t, "owner", "language", "en")
        self.assertIn('language = "en"   # English', t)
        t = setup.set_key(t, "default", "merge_own", True)
        self.assertIn("merge_own = true   # true: ships itself", t)
        t = setup.set_key(t, "default", "autonomy", "full")
        self.assertIn('[default]\nautonomy = "full"', t)
        t = setup.set_key(t, "repo.web-app", "autonomy", "brief")
        self.assertTrue(t.endswith('[repo.web-app]\nautonomy = "brief"\n'))
        self.assertEqual(tomllib.loads(t)["repo"]["web-app"]["autonomy"], "brief")

    def test_only_the_named_table_changes(self):
        t = '[a]\nx = 1\n[b]\nx = 2\n'
        self.assertEqual(tomllib.loads(setup.set_key(t, "b", "x", 3)), {"a": {"x": 1}, "b": {"x": 3}})


@unittest.skipUnless(TEMPLATE.exists() and (KIT / "installer").is_dir(), "kit checkout only")
class ApplyBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home, self.cfg, self.claude = self.tmp / "openhq", self.tmp / "cfg", self.tmp / "claude"
        for d in (self.home, self.cfg, self.claude / "openhq"):
            d.mkdir(parents=True)
        shutil.copy(TEMPLATE, self.home / "policy.toml")
        for rule in ("advisor.md", "deja.md", "hindsight.md", "firecrawl.md", "context-mode.md", "browser-qa.md"):
            shutil.copy(KIT / "templates" / "claude" / rule, self.claude / "openhq" / rule)
        (self.cfg / "home").write_text(str(self.home))
        (self.claude / "settings.json").write_text('{"model": "opus", "advisorModel": "sonnet"}\n')
        env = {"OPENHQ_CONFIG": str(self.cfg), "CLAUDE_CONFIG_DIR": str(self.claude), "OPENHQ_POLICY": ""}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(setup, "CONFIG", self.cfg),
                  mock.patch.object(setup, "CLAUDE", self.claude), mock.patch.object(setup, "KIT_CLAUDE", self.claude),
                  mock.patch.object(setup, "gh_problem", lambda: None), mock.patch.object(setup, "orca_add",
                                                                                     lambda p, dry: f"+ orca {p.name}")):
            p.start()
            self.addCleanup(p.stop)
        self.repo = self.tmp / "web"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    ANSWERS = {"owner": {"language": "en", "retro_day": "Monday", "retro_time": "09:30"},
               "defaults": {"autonomy": "brief"},
               "github": {"enabled": True, "qa_team": "acme/qa"},
               "automations": {"auto_cleanup": True, "off": ["pulse"]},
               "advisor": {"enable": True, "model": "opus"},
               "orca": {"register_home": True, "register_projects": True}}

    def answers(self):
        return {**self.ANSWERS, "projects": [{"path": str(self.repo), "autonomy": "full", "merge_own": True}]}


class Apply(ApplyBase):
    def test_pinned_home_only_accepts_same_domain_projects(self):
        (self.cfg / "domain").write_text("work")
        ans = {"projects": [{"name": "app", "domain": "personal"}]}
        with self.assertRaises(SystemExit):
            setup.apply(ans, dry=False)
        self.assertEqual((self.home / "policy.toml").read_text(), TEMPLATE.read_text())
        ans["projects"][0]["domain"] = "work"
        setup.apply(ans, dry=False)
        repos = tomllib.loads((self.home / "policy.toml").read_text())["repo"]
        self.assertEqual([repos[k]["domain"] for k in ("app", "openhq")], ["work", "work"])

    def test_apply_writes_policy_retro_domains_advisor_and_is_idempotent(self):
        dry = setup.apply(self.answers(), dry=True)
        self.assertIn("advisorModel = opus (was sonnet)", " ".join(dry))
        self.assertEqual(json.loads((self.claude / "settings.json").read_text())["advisorModel"], "sonnet")  # dry
        log = setup.apply(self.answers(), dry=False)
        pol = tomllib.loads((self.home / "policy.toml").read_text())
        self.assertEqual(pol["owner"], {"language": "en", "retro_day": "mon", "retro_time": "09:30"})
        self.assertEqual(pol["default"]["autonomy"], "brief")
        self.assertEqual(pol["repo"]["web"], {"autonomy": "full", "merge_own": True})
        self.assertEqual((pol["adapters"]["github"], pol["github"]["qa_team"]), (True, "acme/qa"))
        self.assertEqual((pol["auto_cleanup"]["enabled"], pol["schedules"]["pulse"]["enabled"]), (True, False))
        self.assertTrue(pol["advisor"]["enabled"])
        self.assertIn("act_and_report", pol)  # the rest of the template survives
        self.assertIn("# autonomy:", (self.home / "policy.toml").read_text())  # and its comments
        doms = tomllib.loads((self.cfg / "retro.toml").read_text())["domains"]
        self.assertEqual(list(doms), ["hq", "projects", "other"])
        s = json.loads((self.claude / "settings.json").read_text())
        self.assertEqual((s["advisorModel"], s["model"]), ("opus", "opus"))
        self.assertIn(setup.ADVISOR_LINE, (self.claude / "CLAUDE.md").read_text())
        self.assertTrue(list(self.claude.glob("settings.json.bak-openhq-*")))
        self.assertIn(f"+ orca {self.repo.name}", log)
        m = json.loads((self.cfg / "install.json").read_text())
        self.assertEqual([e["key"] for e in m["json_edits"]], ["advisorModel"])
        again = [l for l in setup.apply(self.answers(), dry=False) if not l.startswith("+ orca")]
        self.assertEqual(again, [])  # only the Orca lines (stubbed here) come back
        self.assertEqual(json.loads((self.cfg / "install.json").read_text())["json_edits"], m["json_edits"])

    def test_bad_answers_are_refused_before_anything_is_written(self):
        before = (self.home / "policy.toml").read_text()
        for bad in ({"owner": {"language": "de"}}, {"defaults": {"autonomy": "yolo"}},
                    {"automations": {"off": ["nope"]}}, {"projects": [{"autonomy": "full"}]}):
            with self.assertRaises(SystemExit):
                setup.apply(bad, dry=False)
        self.assertEqual((self.home / "policy.toml").read_text(), before)

    def test_typed_values_quoted_repo_keys_and_an_explicit_github_switch(self):
        for bad in ({"github": {"enabled": "false"}}, {"automations": {"auto_cleanup": "yes"}},
                    {"projects": [{"path": str(self.repo), "merge_own": "true"}]}, {"owner": {"retro_time": "25:00"}}):
            with self.assertRaises(SystemExit):
                setup.apply(bad, dry=True)
        dotted = self.tmp / "my.app"
        subprocess.run(["git", "init", "-q", str(dotted)], check=True)
        setup.apply({"projects": [{"path": str(dotted), "autonomy": "brief"}]}, dry=False)
        text = (self.home / "policy.toml").read_text()
        self.assertIn('[repo."my.app"]', text)
        pol = tomllib.loads(text)
        self.assertEqual(pol["repo"]["my.app"], {"autonomy": "brief"})
        self.assertIs(pol["adapters"]["github"], False)  # no [github] answer: off, written out
        self.assertEqual(setup.policy_mismatch(pol, {"projects": [{"name": "my.app", "autonomy": "full"}]}),
                         ["repo.my.app.autonomy is 'brief', not 'full'"])

    def test_github_on_without_a_working_gh_is_said(self):
        with mock.patch.object(setup, "gh_problem", lambda: "not logged in (gh auth login)"):
            log = setup.apply({"github": {"enabled": True}}, dry=True)
            self.assertIn("! GitHub is on but `gh` is not logged in", " ".join(log))
            self.assertNotIn("GitHub is on", " ".join(setup.apply({"github": {"enabled": False}}, dry=True)))

    def test_advisor_yes_then_no_reverts_only_the_kits_edits(self):
        setup.apply(self.answers(), dry=False)
        log = setup.apply({**self.answers(), "advisor": {"enable": False}}, dry=False)
        self.assertIn("advisorModel back to sonnet", " ".join(log))
        self.assertEqual(json.loads((self.claude / "settings.json").read_text())["advisorModel"], "sonnet")
        self.assertNotIn(setup.ADVISOR_LINE, (self.claude / "CLAUDE.md").read_text())
        self.assertEqual(json.loads((self.cfg / "install.json").read_text())["json_edits"], [])
        setup.apply(self.answers(), dry=False)  # yes again, then the user sets their own model
        (self.claude / "settings.json").write_text('{"advisorModel": "haiku"}\n')
        setup.apply({**self.answers(), "advisor": {"enable": False}}, dry=False)
        self.assertEqual(json.loads((self.claude / "settings.json").read_text())["advisorModel"], "haiku")

    def test_orca_paths_match_exactly_and_a_closed_app_is_not_ready(self):
        out = json.dumps({"ok": True, "result": {"repos": [{"path": str(self.tmp / "web-old")}]}})
        self.assertNotIn(self.repo.resolve(), setup.orca_repo_paths(out))
        self.assertIn((self.tmp / "web-old").resolve(), setup.orca_repo_paths(out))
        closed = json.dumps({"ok": True, "result": {"app": {"running": False}}})
        with mock.patch.object(setup, "run", side_effect=lambda cmd, timeout=10: (0, closed if "status" in cmd else "x")), \
                mock.patch.object(setup.shutil, "which", lambda t: "/bin/" + t):
            res = setup.check()
        self.assertFalse(res["orca"]["ok"])
        self.assertIn("start the Orca app", res["orca"]["need"])
        self.assertFalse(res["ready"])

    def test_uninstall_reverts_the_advisor_edits(self):
        setup.apply(self.answers(), dry=False)
        sys.path.insert(0, str(KIT / "installer"))
        import install
        inst = install.Installer(install.main.__globals__["argparse"].Namespace(dry_run=False, verbose=False,
                                                                               purge_state=False))
        inst.cfg, inst.manifest_file = self.cfg, self.cfg / "install.json"
        inst.m = inst.load()
        for e in reversed(inst.m["json_edits"]):
            inst.revert_json(e)
        for e in inst.m["line_edits"]:
            inst.revert_line(e)
        self.assertEqual(json.loads((self.claude / "settings.json").read_text()),
                         {"model": "opus", "advisorModel": "sonnet"})
        self.assertFalse((self.claude / "CLAUDE.md").exists())  # it did not exist before the wizard

    def test_add_project_adds_a_repo_table_and_keeps_earlier_answers(self):
        setup.apply(self.answers(), dry=False)
        other = self.tmp / "api"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        a = SimpleNS(path=str(other), name=None, autonomy="approve", merge_own=False, no_register=False, dry_run=False)
        log = setup.add_project(a)
        pol = tomllib.loads((self.home / "policy.toml").read_text())
        self.assertEqual(set(pol["repo"]), {"web", "api"})
        self.assertEqual(pol["owner"]["language"], "en")
        self.assertIn("+ orca api", log)
        saved = tomllib.loads((self.cfg / "answers.toml").read_text())
        self.assertEqual([p["name"] if "name" in p else Path(p["path"]).name for p in saved["projects"]], ["web", "api"])
        self.assertTrue(saved["advisor"]["enable"])
        with self.assertRaises(SystemExit):
            setup.add_project(SimpleNS(path=str(self.tmp), name=None, autonomy="approve", merge_own=False,
                                       no_register=True, dry_run=True))  # not a git repo

    def test_kind_and_switches_are_written_and_a_locked_rule_is_said(self):
        ans = {"rules": {"packs_off": ["ops"]}, "projects": [
            {"name": "diary", "path": str(self.repo), "kind": "notes", "rules_off": ["secrets", "answer-first"]}]}
        log = setup.apply(ans, dry=False)
        pol = tomllib.loads((self.home / "policy.toml").read_text())
        self.assertEqual(pol["repo"]["diary"]["kind"], "notes")
        self.assertEqual((pol["rules"]["packs_off"], pol["rules"]["measure_days"]), (["ops"], 7))
        self.assertTrue(any("secrets is a safety rule and stays on" in x for x in log), log)
        self.assertEqual(setup.show()["rules"]["projects"]["diary"], ["core", "communication"])
        for bad in ({"kind": "poetry"}, {"packs": ["poems"]}, {"rules_off": "tests"}):
            with self.assertRaises(SystemExit):
                setup.apply({"projects": [{"name": "diary", **bad}]}, dry=True)

    def test_add_project_with_a_kind_and_without_one(self):
        ns = dict(name=None, autonomy="approve", merge_own=False, no_register=True, dry_run=False)
        setup.add_project(SimpleNS(path=str(self.repo), kind="personal", **ns))
        other = self.tmp / "api"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        setup.add_project(SimpleNS(path=str(other), kind=None, **ns))
        repos = tomllib.loads((self.home / "policy.toml").read_text())["repo"]
        self.assertEqual((repos["web"]["kind"], "kind" in repos["api"]), ("personal", False))

    def test_propose_looks_at_the_files(self):
        (self.repo / "package.json").write_text("{}")
        notes = self.tmp / "journal"
        (notes / "2030").mkdir(parents=True)
        (notes / "2030" / "may.md").write_text("x")
        got = {r["name"]: r for r in setup.propose([str(self.repo), str(notes)])}
        self.assertEqual((got["web"]["kind"], got["journal"]["kind"]), ("code", "notes"))
        self.assertEqual(got["journal"]["packs"], ["core", "communication"])

    def test_cli_apply_dry_run_prints_and_writes_nothing(self):
        f = self.tmp / "answers.toml"
        f.write_text('[owner]\nlanguage = "en"\n')
        before = (self.home / "policy.toml").read_text()
        buf = io.StringIO()
        with redirect_stdout(buf):
            setup.main(["apply", "--answers", str(f), "--dry-run"])
        self.assertIn("dry run: ~", buf.getvalue())
        self.assertEqual((self.home / "policy.toml").read_text(), before)


class Integrations(ApplyBase):
    def on_path(self, *cmds):
        return mock.patch.object(setup.shutil, "which", lambda c: f"/opt/bin/{c}" if c in cmds else None)

    def test_yes_for_detected_tools_imports_rules_records_policy_and_no_reverts(self):
        (self.claude / "CLAUDE.md").write_text("# mine\n")
        ans = {"integrations": {"deja": True, "hindsight": True}}
        with self.on_path("deja", "hs"):
            dry = setup.apply(ans, dry=True)
            self.assertIn("+ @~/.claude/openhq/deja.md", " ".join(dry))
            self.assertEqual((self.claude / "CLAUDE.md").read_text(), "# mine\n")  # dry run wrote nothing
            setup.apply(ans, dry=False)
            text = (self.claude / "CLAUDE.md").read_text()
            self.assertEqual(text, "# mine\n@~/.claude/openhq/deja.md\n@~/.claude/openhq/hindsight.md\n")
            pol = tomllib.loads((self.home / "policy.toml").read_text())
            self.assertEqual(pol["integrations"], {"deja": True, "hindsight": True})
            self.assertIn("# `deja` (past sessions)", (self.home / "policy.toml").read_text())  # comment kept
            self.assertEqual(setup.apply(ans, dry=False), ["= nothing to change"])  # idempotent
            log = setup.apply({"integrations": {"hindsight": False}}, dry=False)
            self.assertIn("- @~/.claude/openhq/hindsight.md", " ".join(log))
        self.assertEqual((self.claude / "CLAUDE.md").read_text(), "# mine\n@~/.claude/openhq/deja.md\n")
        pol = tomllib.loads((self.home / "policy.toml").read_text())
        self.assertEqual(pol["integrations"], {"deja": True, "hindsight": False})
        lines = [e["line"] for e in json.loads((self.cfg / "install.json").read_text())["line_edits"]]
        self.assertEqual(lines, ["@~/.claude/openhq/deja.md"])
        sys.path.insert(0, str(KIT / "installer"))
        import install  # uninstall takes the rest out and leaves the owner's own line
        inst = install.Installer(install.main.__globals__["argparse"].Namespace(dry_run=False, verbose=False,
                                                                               purge_state=False))
        inst.cfg, inst.manifest_file = self.cfg, self.cfg / "install.json"
        inst.m = inst.load()
        for e in reversed(inst.m["line_edits"]):
            inst.revert_line(e)
        self.assertEqual((self.claude / "CLAUDE.md").read_text(), "# mine\n")

    def test_uninstall_of_several_lines_removes_a_claude_md_the_kit_created(self):
        with self.on_path("deja", "hs"):
            setup.apply({**self.answers(), "integrations": {"deja": True, "hindsight": True}}, dry=False)
        edits = json.loads((self.cfg / "install.json").read_text())["line_edits"]
        self.assertEqual(len(edits), 3)
        self.assertEqual(Path(edits[2]["backup"]).read_text(), "@~/.claude/openhq/advisor.md\n@~/.claude/openhq/deja.md\n")
        self.assertEqual(Path(edits[1]["backup"]).read_text(), "@~/.claude/openhq/advisor.md\n")  # not overwritten
        sys.path.insert(0, str(KIT / "installer"))
        import install
        inst = install.Installer(install.main.__globals__["argparse"].Namespace(dry_run=False, verbose=False,
                                                                               purge_state=False))
        inst.cfg, inst.manifest_file = self.cfg, self.cfg / "install.json"
        inst.m = inst.load()
        with redirect_stdout(io.StringIO()):
            for e in reversed(inst.m["line_edits"]):  # the order uninstall() uses
                inst.revert_line(e)
        self.assertFalse((self.claude / "CLAUDE.md").exists())
        self.assertEqual(list(self.claude.glob("CLAUDE.md.bak-*")), [])

    def test_yes_for_a_missing_tool_is_said_and_recorded_off(self):
        with self.on_path("deja"):
            log = setup.apply({"integrations": {"deja": True, "hindsight": True}}, dry=False)
        self.assertIn("! hindsight: `hs` is not on PATH, so it stays off", " ".join(log))
        self.assertEqual(tomllib.loads((self.home / "policy.toml").read_text())["integrations"],
                         {"deja": True, "hindsight": False})
        self.assertNotIn("hindsight.md", (self.claude / "CLAUDE.md").read_text())
        with self.on_path():  # the tool went away: a rerun takes its rule out again
            log = setup.apply({"integrations": {"deja": True}}, dry=False)
        self.assertIn("- @~/.claude/openhq/deja.md", " ".join(log))
        self.assertIs(tomllib.loads((self.home / "policy.toml").read_text())["integrations"]["deja"], False)

    def test_no_answer_leaves_the_policy_key_out_and_bad_answers_are_refused(self):
        with self.on_path("deja", "hs"):
            setup.apply({"owner": {"language": "en"}}, dry=False)
        self.assertEqual(tomllib.loads((self.home / "policy.toml").read_text()).get("integrations"), {})
        for bad in ({"integrations": {"deja": "yes"}}, {"integrations": {"cognee": True}}):
            with self.assertRaises(SystemExit):
                setup.apply(bad, dry=True)

    def test_check_reports_the_tools_as_optional(self):
        with self.on_path("deja"), mock.patch.object(setup, "run", lambda cmd, timeout=10: (0, "deja 9.9.9")):
            res = setup.check()
        self.assertEqual((res["deja"]["ok"], res["deja"]["detail"], res["hindsight"]["ok"]), (True, "deja 9.9.9", False))
        self.assertTrue(res["hindsight"]["optional"])
        self.assertIn("docs/integrations.md", res["hindsight"]["need"])
        self.assertEqual(set(res["stack"]), set(setup.STACK_TOOLS))
        self.assertNotIn("hindsight", [k for k in ("python", "orca", "claude", "git", "installed")])

    def test_work_tools_detect_by_command_or_plugin_and_import_their_rules(self):
        (self.claude / "settings.json").write_text(json.dumps({"enabledPlugins": {"context-mode@context-mode": True}}))
        ans = {"integrations": {"browser_qa": True, "context_mode": True, "firecrawl": True}}
        with self.on_path("orca"):  # Orca is there; firecrawl is not; context-mode only as a plugin
            self.assertEqual(setup.detect("context_mode"), "plugin context-mode")
            self.assertEqual(setup.detect("browser_qa"), "/opt/bin/orca")
            log = setup.apply(ans, dry=False)
        text = (self.claude / "CLAUDE.md").read_text()
        self.assertIn("@~/.claude/openhq/browser-qa.md", text)
        self.assertIn("@~/.claude/openhq/context-mode.md", text)
        self.assertNotIn("firecrawl.md", text)
        self.assertIn("! firecrawl: `firecrawl` is not on PATH", " ".join(log))
        pol = tomllib.loads((self.home / "policy.toml").read_text())["integrations"]
        self.assertEqual(pol, {"browser_qa": True, "context_mode": True, "firecrawl": False})
        (self.claude / "settings.json").write_text(json.dumps({"enabledPlugins": {"context-mode@context-mode": False}}))
        with self.on_path():
            self.assertIsNone(setup.detect("context_mode"))  # a disabled plugin is not found

    def test_add_project_keeps_the_integration_answers(self):
        with self.on_path("deja", "hs"):
            setup.apply({"integrations": {"deja": True}}, dry=False)
            setup.add_project(SimpleNS(path=str(self.repo), name=None, autonomy="approve", merge_own=False,
                                       no_register=True, dry_run=False))
        saved = tomllib.loads((self.cfg / "answers.toml").read_text())
        self.assertEqual(saved["integrations"], {"deja": True})
        self.assertIn("@~/.claude/openhq/deja.md", (self.claude / "CLAUDE.md").read_text())


class SimpleNS:
    def __init__(self, **kw):
        self.__dict__.update(kw)


if __name__ == "__main__":
    unittest.main()


class SettingsAndGitGuard(ApplyBase):
    """v0.1.2: transcript retention, the optional global git guard, minimum versions."""

    def setUp(self):
        super().setUp()
        (self.claude / "hooks").mkdir()
        shutil.copy(KIT / "hooks" / "git-guard.sh", self.claude / "hooks" / "git-guard.sh")
        d = json.loads((self.claude / "settings.json").read_text())
        d["hooks"] = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine.sh"}]}]}
        self.before = d
        (self.claude / "settings.json").write_text(json.dumps(d))

    def installer(self):
        sys.path.insert(0, str(KIT / "installer"))
        import install
        inst = install.Installer(install.main.__globals__["argparse"].Namespace(dry_run=False, verbose=False,
                                                                               purge_state=False))
        inst.cfg, inst.manifest_file = self.cfg, self.cfg / "install.json"
        inst.m = inst.load()
        return inst

    def settings(self):
        return json.loads((self.claude / "settings.json").read_text())

    def test_retention_and_guard_on_then_uninstall_puts_everything_back(self):
        log = setup.apply({"claude": {"keep_transcripts_days": 36500}, "hooks": {"git_guard": True}}, dry=False)
        self.assertTrue(any("cleanupPeriodDays = 36500" in ln for ln in log), log)
        s = self.settings()
        self.assertEqual(s["cleanupPeriodDays"], 36500)
        self.assertTrue(setup.git_guard_on(s))
        self.assertEqual(s["hooks"]["PreToolUse"][0]["hooks"][0]["command"], "mine.sh")  # the user's hook stays
        self.assertTrue(setup.check()["git_guard"]["ok"])
        self.assertEqual(setup.apply({"hooks": {"git_guard": True}}, dry=False), ["= nothing to change"])
        raw = (self.claude / "settings.json").read_text()
        self.installer().revert_settings()
        self.assertNotEqual(raw, json.dumps(self.before))
        self.assertEqual((self.claude / "settings.json").read_text(), json.dumps(self.before))  # byte for byte

    def test_guard_no_takes_out_only_the_kits_entry(self):
        setup.apply({"hooks": {"git_guard": True}}, dry=False)
        setup.apply({"hooks": {"git_guard": False}}, dry=False)
        self.assertEqual(self.settings(), self.before)
        self.assertEqual(json.loads((self.cfg / "install.json").read_text())["hook_edits"], [])

    def test_task_hooks_on_then_no_then_uninstall(self):
        log = setup.apply({"hooks": {"task_recall": True, "git_guard": True}}, dry=False)
        self.assertEqual(sum("openhq task hook" in ln for ln in log), 2, log)
        s = self.settings()
        self.assertTrue(setup.task_hooks_on(s))
        self.assertEqual(s["hooks"]["PreToolUse"][0]["hooks"][0]["command"], "mine.sh")  # the user's hook stays
        start = [h["command"] for m in s["hooks"]["SessionStart"] if m["matcher"] == "compact|resume" for h in m["hooks"]]
        self.assertTrue(any(c.endswith("hq.py\" task-recall 2>/dev/null || true") for c in start), start)
        self.assertTrue(setup.check()["task_recall"]["ok"])
        self.assertEqual(setup.apply({"hooks": {"task_recall": True}}, dry=False), ["= nothing to change"])
        setup.apply({"hooks": {"task_recall": False}}, dry=False)
        s = self.settings()
        self.assertFalse(setup.task_hooks_on(s))
        self.assertTrue(setup.git_guard_on(s))  # a no to one kit hook keeps the other
        self.assertNotIn("SessionStart", s["hooks"])
        setup.apply({"hooks": {"task_recall": True}}, dry=False)
        self.installer().revert_settings()
        self.assertEqual(self.settings(), self.before)
        self.assertTrue(setup.validate({"hooks": {"task_recall": "yes"}}))
        self.assertEqual(setup.validate({"hooks": {"task_recall": False}}), [])

    def test_bad_retention_answers_are_refused(self):
        for bad in (0, 30, "36500", True):
            self.assertTrue(setup.validate({"claude": {"keep_transcripts_days": bad}}), bad)
        self.assertTrue(setup.validate({"hooks": {"git_guard": "yes"}}))
        self.assertEqual(setup.validate({"claude": {"keep_transcripts_days": 365}, "hooks": {"git_guard": False}}), [])

    def test_check_warns_on_old_versions_and_low_retention(self):
        def run(cmd, timeout=10):
            if cmd[-1] == "--version":
                return 0, "1.3.0" if "orca" in cmd[0] else "2.0.1 (Claude Code)"
            return 0, json.dumps({"result": {"app": {"running": True}}})
        with mock.patch.object(setup, "run", side_effect=run), mock.patch.object(setup.shutil, "which", lambda t: "/bin/" + t):
            res = setup.check()
        self.assertIn("older than 1.4.251", res["orca"]["warn"])
        self.assertIn("older than 2.1.312", res["claude"]["warn"])
        self.assertTrue(res["orca"]["ok"])  # a warning, not a stop
        self.assertFalse(res["transcripts"]["ok"])
        self.assertNotIn("jq", res)
        with mock.patch.object(setup, "run", side_effect=lambda cmd, timeout=10: (0, "9.9.9")), \
                mock.patch.object(setup.shutil, "which", lambda t: "/bin/" + t):
            self.assertNotIn("warn", setup.check()["claude"])


@unittest.skipUnless((KIT / "hooks").is_dir(), "kit checkout only")
class Hooks(unittest.TestCase):
    """The kit's hook scripts, run as Claude Code runs them (JSON on stdin)."""

    def hook(self, name, payload, env=None, cwd=None, shell="sh"):
        r = subprocess.run([shell, str(KIT / "hooks" / name)], input=json.dumps(payload), capture_output=True,
                           text=True, env={**os.environ, **(env or {})}, cwd=cwd, timeout=30)
        return json.loads(r.stdout) if r.stdout.strip() else None

    def test_send_guard_denies_sending_tools_and_lets_reads_through(self):
        deny = ["mcp__slack__slack_send_message", "mcp__plugin_slack_slack__slack_schedule_message",
                "mcp__claude_ai_Gmail__send_email", "mcp__x__reply_to_thread", "mcp__slack__chat_postMessage",
                "mcp__trello__add_comment", "mcp__gh__create_comment", "mcp__tg__forward_messages",
                "mcp__wp__publish_post"]
        allow = ["mcp__telegram__get_history", "mcp__trello__get_card_comments", "mcp__x__list_posts", "Bash",
                 "mcp__gmail__create_draft", "mcp__x__get_sender_info", "mcp__db__postgres_query",
                 "mcp__cal__schedule_event"]
        for t in deny:
            out = self.hook("hq-send-guard.sh", {"tool_name": t, "tool_input": {}})
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny", t)
        for t in allow:
            self.assertIsNone(self.hook("hq-send-guard.sh", {"tool_name": t, "tool_input": {}}), t)
        self.assertIsNone(self.hook("hq-send-guard.sh", {"tool_name": deny[0]}, env={"HQ_SEND_ALLOW": deny[0]}))

    def test_git_guard_blocks_markers_and_skipped_hooks(self):
        repo = Path(tempfile.mkdtemp())
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.hooksPath=/dev/null"]
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "i"], check=True)
        (repo / "f.txt").write_text("a\n<<<<<<< HEAD\nb\n")
        subprocess.run([*git, "add", "f.txt"], check=True)

        def reason(cmd):
            out = self.hook("git-guard.sh", {"tool_input": {"command": cmd}}, cwd=repo, shell="bash")
            return (out or {}).get("hookSpecificOutput", {}).get("permissionDecisionReason")
        self.assertIn("conflict markers", reason("git commit -m x"))
        self.assertIn("skips the pre-commit hooks", reason("git commit --no-verify -m x"))
        self.assertIsNone(reason("git status"))
        (repo / "f.txt").write_text("a\n")
        subprocess.run([*git, "add", "f.txt"], check=True)
        self.assertIsNone(reason("git commit -m ok"))
        self.assertIsNone(reason("ALLOW_NO_VERIFY=1 git commit -n -m ok"))
        self.assertIn("skips", reason("LEFTHOOK=0 git commit -m ok"))

    def test_memory_guard_needs_no_jq(self):
        home = Path(tempfile.mkdtemp())
        (home / ".config" / "openhq").mkdir(parents=True)
        (home / ".config" / "openhq" / "python").write_text(sys.executable)
        bin_dir = Path(tempfile.mkdtemp())  # a PATH without jq (and without python3: the recorded one is used)
        for tool in ("cat",):
            (bin_dir / tool).symlink_to(shutil.which(tool))
        helper = home / ".local" / "bin" / "vpn-up"
        r = subprocess.run(["/bin/sh", str(KIT / "hooks" / "hq-memory-guard.sh")],
                           input=json.dumps({"tool_input": {"file_path": str(helper)}}), capture_output=True,
                           text=True, env={"PATH": str(bin_dir), "HOME": str(home)}, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        ctx = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "PostToolUse")
        self.assertIn("runbooks.md", ctx["additionalContext"])
