"""Rule packs and their switches: what reaches the HQ session and what reaches a worker of one project.

Run: python3 -m unittest discover -s skills/openhq/tests -v
"""
import json
import os
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_hq  # noqa: E402  (sets the scratch environment before hq is imported)

hq = test_hq.hq
import hq_rules  # noqa: E402

KIT = HERE.parents[2]
NOTES = {"repo": {"journal": {"kind": "notes"}, "web": {"kind": "code"}}}
SAFETY = {"secrets", "irreversible", "money", "owner-name"}
# sentences of the engine itself (not of the catalogue) that only a code project may see
CODE_SENTENCES = ("Commit on this branch", "gh pr merge", "gh run", "has a UI", "open a PR", "CI has started", "CI run",
                  "watch CI")


def task(repo, shape="ship", **kw):
    return {"id": "T5", "title": "t", "task": "do it", "done": "it is done", "shape": shape, "repo": repo,
            "deliver": "none" if shape == "ship" else None, **kw}


class Base(test_hq.TempState):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(hq, "HQ_HOME", self.tmp)
        p.start()
        self.addCleanup(p.stop)

    def policy(self, policy):
        p = mock.patch.object(hq, "load_policy", return_value=policy)
        p.start()
        self.addCleanup(p.stop)

    def own(self, text):
        (self.tmp / "rules.own.toml").write_text(text)

    def cmd(self, *args):
        ns = hq.build_parser().parse_args(args)
        return test_hq.io_capture(lambda: ns.fn(ns))


class Catalogue(unittest.TestCase):
    def test_every_rule_is_well_formed_and_the_safety_rules_are_locked(self):
        rules = hq_rules.catalogue()["rules"]
        ids = [r["id"] for r in rules]
        self.assertEqual(len(ids), len(set(ids)))
        for r in rules:
            self.assertIn(r["pack"], hq_rules.packs(), r["id"])
            self.assertIn(r.get("for", "both"), hq_rules.AUDIENCES, r["id"])
            self.assertTrue(set(r.get("shapes", ())) <= set(hq_rules.SHAPES), r["id"])
            for k in ("text", "why"):
                self.assertTrue(r[k].endswith(".") and "\n" not in r[k], (r["id"], k))
        self.assertEqual({r["id"] for r in rules if r.get("locked")}, SAFETY)
        for kind, packs in hq_rules.kinds().items():
            self.assertTrue(set(packs) <= set(hq_rules.packs()), kind)

    def test_no_switch_means_every_rule(self):
        for project in (None, "web"):
            eff = hq_rules.resolve({}, Path("/none"), project)
            self.assertTrue(all(r["on"] for r in eff["rules"]))
            self.assertEqual(eff["notices"], [])


class Switches(Base):
    def on(self, policy, project=None):
        return {r["id"] for r in hq_rules.resolve(policy, self.tmp, project)["rules"] if r["on"]}

    def test_a_pack_goes_off_for_the_hq_and_for_one_project(self):
        off = {"rules": {"packs_off": ["ops"]}, "repo": {"server": {"packs": ["core", "ops"]}, "web": {}}}
        self.assertNotIn("way-back", self.on(off))
        self.assertNotIn("way-back", self.on(off, "web"))
        self.assertIn("way-back", self.on(off, "server"))  # the project named it itself
        self.assertNotIn("tests", self.on(off, "server"))
        self.assertIn("tests", self.on(off))

    def test_one_rule_by_id_and_the_project_beats_the_hq(self):
        pol = {"rules": {"off": ["tests", "full-paths"], "on": ["sources"], "packs_off": ["research"]},
               "repo": {"web": {"rules_on": ["tests"], "rules_off": ["answer-first"]}}}
        self.assertFalse({"tests", "full-paths"} & self.on(pol))
        self.assertIn("sources", self.on(pol))
        self.assertNotIn("checked-numbers", self.on(pol))
        web = self.on(pol, "web")
        self.assertIn("tests", web)
        self.assertFalse({"answer-first", "full-paths"} & web)
        self.assertIn("answer-first", self.on(pol, "api"))

    def test_the_default_table_covers_every_project_and_the_project_overrides_it(self):
        pol = {"default": {"kind": "personal", "rules_off": ["full-paths"]},
               "repo": {"web": {"kind": "code", "rules_on": ["full-paths"]}}}
        self.assertNotIn("tests", self.on(pol, "anything"))
        self.assertTrue({"tests", "full-paths"} <= self.on(pol, "web"))
        self.assertIn("tests", self.on(pol))  # [default] is about projects, not about the HQ session

    def test_safety_rules_refuse_every_switch_and_say_so(self):
        for pol in ({"rules": {"off": sorted(SAFETY)}, "repo": {"x": {}}}, {"repo": {"x": {"rules_off": sorted(SAFETY)}}},
                    {"repo": {"x": {"packs": []}}}, {"rules": {"packs_off": list(hq_rules.packs())}, "repo": {"x": {}}}):
            eff = hq_rules.resolve(pol, self.tmp, "x")
            self.assertTrue(SAFETY <= {r["id"] for r in eff["rules"] if r["on"]}, pol)
            self.assertIn("stay", " ".join(eff["notices"]), pol)
        self.policy({"repo": {"x": {"rules_off": ["money"]}}})
        self.assertIn("[repo.x] rules_off: money is a safety rule and stays on", hq.pack_rules_text())  # HQ start
        self.assertIn("money is a safety rule and stays on", self.cmd("rules", "--project", "x"))

    def test_an_unknown_rule_is_named_and_an_unknown_pack_or_kind_is_a_policy_error(self):
        eff = hq_rules.resolve({"rules": {"off": ["no-such"]}}, self.tmp)
        self.assertEqual(eff["notices"], ["[rules] off: no rule has the id no-such"])
        self.assertEqual(hq.policy_problems({"rules": {"off": ["no-such"]}}), [])
        for bad in ({"rules": {"packs_off": ["poems"]}}, {"rules": {"off": "tests"}}, {"default": {"kind": "poetry"}},
                    {"repo": {"x": {"packs": "code"}}}, {"repo": {"x": {"kind": 5}}}, {"repo": {"x": {"rules_on": [1]}}}):
            self.assertTrue(hq.policy_problems(bad), bad)

    def test_wrong_types_never_raise(self):
        for bad in ({"rules": 5}, {"rules": {"off": 5, "packs_off": "ops"}}, {"default": 5, "repo": 5},
                    {"repo": {"x": 5}}, {"repo": {"x": {"kind": [1], "packs": 5, "rules_off": {"a": 1}}}}):
            for project in (None, "x"):
                self.assertTrue(SAFETY <= {r["id"] for r in hq_rules.resolve(bad, self.tmp, project)["rules"] if r["on"]})
            hq_rules.own_choices(bad)
            hq_rules.all_notices(bad, self.tmp)


class OwnRules(Base):
    OWN = ('[[rule]]\nid = "metric"\ntext = "Use metric units."\n\n'
           '[[rule]]\nid = "log"\ntext = "Keep the change log."\nfor = "worker"\nprojects = ["web"]\n\n'
           '[[rule]]\nid = "lint"\ntext = "Run the linter."\npack = "code"\n')

    def test_they_reach_the_right_readers_and_follow_the_switches(self):
        self.own(self.OWN)
        self.policy({"repo": {"web": {}, "journal": {"kind": "notes"}, "quiet": {"rules_off": ["own.metric"]}}})
        hq_text = hq.pack_rules_text()
        self.assertIn("Use metric units.", hq_text)
        self.assertNotIn("Keep the change log.", hq_text)
        web, journal, quiet = (hq.task_brief(task(r)) for r in ("web", "journal", "quiet"))
        for text in ("Use metric units.", "Keep the change log.", "Run the linter."):
            self.assertIn(text, web)
        self.assertIn("Use metric units.", journal)
        self.assertNotIn("Run the linter.", journal)
        self.assertNotIn("Keep the change log.", journal)
        self.assertNotIn("Use metric units.", quiet)

    def test_a_broken_entry_is_named_and_the_others_count(self):
        self.own('[[rule]]\nid = "ok"\ntext = "Fine."\n[[rule]]\nid = "Bad Id"\ntext = "x"\n[[rule]]\nid = "empty"\n')
        rules, notes = hq_rules.own_rules(self.tmp)
        self.assertEqual([r["id"] for r in rules], ["own.ok"])
        self.assertEqual(len(notes), 2)
        self.own("[[rule]\n")
        self.assertIn("cannot be read", hq_rules.own_rules(self.tmp)[1][0])

    @unittest.skipUnless((KIT / "templates" / "home").is_dir(), "kit checkout only")
    def test_the_template_holds_no_active_rule(self):
        self.assertEqual(tomllib.loads((KIT / "templates" / "home" / "rules.own.toml").read_text()), {})


class Reach(Base):
    """A switched-off rule is in no text the agent gets."""

    def test_a_notes_project_gets_no_code_rule_test_or_pull_request_in_any_shape(self):
        self.policy({**NOTES, "repo": {**NOTES["repo"], "journal": {"kind": "notes", "merge_own": True, "qa": "browser"}}})
        eff = hq_rules.resolve(hq.load_policy(), self.tmp, "journal")
        off = [r["text"] for r in eff["rules"] if not r["on"]]
        self.assertTrue(off)
        for t in (task("journal"), task("journal", "scout"), task("journal", "review", pr_ref="a/b#1")):
            texts = [hq.task_brief(t), hq.task_recall_text({}, t), hq.task_precompact_text(t)]
            for text in texts:
                self.assertEqual([x for x in off if x in text], [], t["shape"])
            self.assertEqual([s for s in CODE_SENTENCES if s in texts[0]], [], t["shape"])
        self.assertIn("no test run, commit, branch or pull request is expected", hq.task_brief(task("journal")))

    def test_a_code_project_keeps_its_rules_and_gates(self):
        self.policy({"repo": {"web": {"kind": "code", "merge_own": True, "qa": "browser"}, "api": {}}})
        b = hq.task_brief(task("web", deliver="pr"))
        for x in ("open a PR", "gh pr merge", "has a UI", "Add a test that fails without your change", "# Rules for this project"):
            self.assertIn(x, b)
        self.assertIn("CI has started", hq.task_brief(task("api", deliver="pr")))

    def test_a_built_in_sentence_follows_its_rule(self):
        t = task("web")
        self.policy({"repo": {"web": {}}})
        full = hq.task_brief(t)
        for rid, sentence in (("root-cause", "Root cause first."), ("knowledge-first", "knowledge/index.md"),
                              ("one-helper", "Use one helper per check."), ("no-idle-waits", "foreground `sleep` loop"),
                              ("finish-here", "Finish all doable tails here")):
            self.assertIn(sentence, full)
            with mock.patch.object(hq, "load_policy", return_value={"repo": {"web": {"rules_off": [rid]}}}):
                self.assertNotIn(sentence, hq.task_brief(t), rid)

    def test_a_pack_that_is_off_does_not_reach_the_hq_session(self):
        self.policy({"rules": {"packs_off": ["code", "ops"], "off": ["pause"]}})
        text = hq.pack_rules_text()
        off = [r["text"] for r in hq_rules.resolve(hq.load_policy(), self.tmp)["rules"] if not r["on"]]
        self.assertTrue(len(off) > 10)
        self.assertEqual([x for x in off if x in text], [])
        self.assertIn("## communication", text)

    def test_the_hq_session_hears_about_projects_with_their_own_switches(self):
        self.policy(NOTES)
        self.assertIn("- journal: kind = notes", hq.pack_rules_text())

    def test_a_long_own_list_stays_under_the_hook_limit_and_names_the_safety_rules(self):
        self.own("".join(f'[[rule]]\nid = "r{i}"\ntext = "{"word " * 30}{i}."\n' for i in range(120)))
        self.policy({})
        text = hq.pack_rules_text()
        self.assertLessEqual(len(text), hq.HOOK_MAX_CHARS)
        self.assertIn("run `hq.py rules --hq` now", text)
        for r in hq_rules.catalogue()["rules"]:
            if r.get("locked"):
                self.assertIn(r["text"], text)

    def test_only_the_hq_home_gets_the_hook_text(self):
        self.policy({})
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": "/some/checkout"}), \
                mock.patch.object(hq, "is_hq_home", return_value=False):
            self.assertEqual(self.cmd("hook-pack-rules"), "")
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.tmp)}), \
                mock.patch.object(hq, "is_hq_home", return_value=True):
            self.assertIn("OpenHQ rules in force", self.cmd("hook-pack-rules"))


class RecallBudget(Base):
    def recall(self):
        state = {"decisions": {str(i): {"id": i, "status": "open", "summary": "s " * 60, "proposal": "p " * 60,
                                        "opened_ms": test_hq.NOW} for i in range(1, 60)}}
        hq.STATE_FILE.write_text(json.dumps(state))
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": ""}):
            return self.cmd("recall", "--no-deja")

    def test_an_old_settings_file_gets_the_rules_with_recall_inside_one_limit(self):
        self.policy({})
        text = self.recall()
        self.assertLessEqual(len(text), 10_000)
        self.assertIn("# OpenHQ recall", text)
        self.assertIn("rows left out for size", text)
        for r in hq_rules.catalogue()["rules"]:
            if r.get("locked"):
                self.assertIn(r["text"], text)

    def test_with_the_hook_registered_recall_leaves_the_rules_to_it(self):
        self.policy({})
        (self.tmp / ".claude").mkdir()
        (self.tmp / ".claude" / "settings.json").write_text('{"x": "hq.py hook-pack-rules"}')
        text = self.recall()
        self.assertNotIn("OpenHQ rules in force", text)
        self.assertLessEqual(len(text), 10_000)

    def test_the_old_flat_list_is_named(self):
        self.policy({})
        self.assertNotIn("rule list of OpenHQ 0.5.0", hq.pack_rules_text())
        (self.tmp / "CLAUDE.md").write_text("# OpenHQ\n\n## Operating rules\n\n- x\n")
        self.assertIn("rule list of OpenHQ 0.5.0", hq.pack_rules_text())
        self.assertIn("rule list of OpenHQ 0.5.0", self.cmd("rules", "--project", "web"))


class Commands(Base):
    def test_rules_project_shows_each_rule_and_its_source(self):
        self.own('[[rule]]\nid = "metric"\ntext = "Use metric units."\nwhy = "Readers."\n')
        self.policy({**NOTES, "rules": {"off": ["full-paths"]}})
        out = self.cmd("rules", "--project", "journal")
        self.assertIn("[on]  secrets · core · from kit · locked", out)
        self.assertIn("[on]  own.metric · own · from rules.own.toml", out)
        self.assertIn("[off] tests · code · pack not in [repo.journal] kind = notes", out)
        self.assertIn("[off] full-paths · communication · [rules] off", out)
        self.assertIn("has no [repo.other]", self.cmd("rules", "--project", "other"))
        rows = {r["id"]: r for r in json.loads(self.cmd("rules", "--project", "journal", "--json"))["rules"]}
        self.assertEqual((rows["tests"]["on"], rows["secrets"]["locked"]), (False, True))
        self.assertIn("Rules of the HQ session", self.cmd("rules", "--hq"))

    def test_rule_on_exits_one_only_when_it_is_off(self):
        self.policy(NOTES)
        for repo, name, code in (("journal", "code", 1), ("journal", "tests", 1), ("web", "code", 0), ("journal", "secrets", 0),
                                 (None, "code", 0)):
            with mock.patch.object(hq, "repo_of_path", return_value=repo), self.assertRaises(SystemExit) as e:
                self.cmd("rule-on", name, "--cwd", "/x")
            self.assertEqual(e.exception.code, code, (repo, name))
        with mock.patch.object(hq, "repo_of_path", side_effect=RuntimeError), self.assertRaises(SystemExit) as e:
            self.cmd("rule-on", "code", "--cwd", "/x")
        self.assertEqual(e.exception.code, 0)

    def test_a_worktree_belongs_to_its_main_checkout(self):
        main = self.tmp / "journal"
        git = ["git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.hooksPath=/dev/null"]
        subprocess.run(["git", "init", "-q", str(main)], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "i"], check=True)
        subprocess.run([*git, "worktree", "add", "-q", str(self.tmp / "wt")], check=True, capture_output=True)
        self.assertEqual(hq.repo_of_path(str(self.tmp / "wt")), "journal")
        self.assertIsNone(hq.repo_of_path(str(self.tmp)))

    @unittest.skipUnless((KIT / "hooks" / "git-guard.sh").is_file(), "kit checkout only")
    def test_the_git_guard_follows_the_code_pack(self):
        repo, home = self.tmp / "journal", self.tmp / "user"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (home / ".claude" / "skills").mkdir(parents=True)
        (home / ".claude" / "skills" / "openhq").symlink_to(KIT / "skills" / "openhq")
        pol = self.tmp / "policy.toml"
        env = {**os.environ, "HOME": str(home), "OPENHQ_POLICY": str(pol), "OPENHQ_STATE": str(self.tmp / "st"),
               "OPENHQ_HOME": str(self.tmp)}

        def denied(kind):
            pol.write_text(f'[repo.journal]\nkind = "{kind}"\n')
            r = subprocess.run(["bash", str(KIT / "hooks" / "git-guard.sh")], cwd=repo, env=env, text=True,
                               input=json.dumps({"tool_input": {"command": "git commit --no-verify -m x"}}),
                               capture_output=True)
            return "deny" in r.stdout
        self.assertEqual((denied("code"), denied("notes")), (True, False))


class StartDeliver(test_hq.StartBase):
    def brief_of(self, out):
        return (self.tmp / "briefs" / f"{out['task']}.md").read_text()

    def test_a_ship_task_without_the_code_pack_needs_no_deliver_and_a_code_one_does(self):
        repo = self.wt["repo"]
        out = self.start(shape="ship", policy={"repo": {repo: {"kind": "notes"}}})
        self.assertIn("no test run, commit, branch or pull request", self.brief_of(out))
        with self.assertRaises(SystemExit) as e:
            self.start(shape="ship", policy={"repo": {repo: {"kind": "code"}}})
        self.assertIn("needs --deliver", str(e.exception.code))
        self.assertIn("--deliver pr asks", hq.start_deliver_warning("journal", "pr", False))
        self.assertIsNone(hq.start_deliver_warning("web", "pr", True))


class SmallPorts(Base):
    def test_an_unreadable_workspace_name_is_warned_about(self):
        self.policy({"repo": {"quiet": {"rules_off": ["readable-names"]}}})
        for name in ("T123", "wt2", "tmp", "123", "task-7", "me/wt-3"):
            self.assertIn("unreadable-name", hq.start_name_warning(name, "Fix the login page", "web") or "", name)
        for name in ("login-retry", "me/fix-login", "ipv6-support", "v2-api", None):
            self.assertIsNone(hq.start_name_warning(name, "x", "web"), name)
        self.assertIsNone(hq.start_name_warning("T123", "x", "quiet"))

    def test_one_question_per_decision_is_a_hint(self):
        self.assertIn("2 questions", hq.question_hint("Ship it today?", "And who tells the client?"))
        self.assertIn("without numbers", hq.question_hint("Blue or green button?", "blue"))
        for s, p in (("Blue or green button?", "1. blue (recommended) 2. green"), ("Merge the login fix?", "merge it"),
                     ("Restart the worker", "see https://x.test/?a=1&b=2?c"), ("Reply to «really? why?»", "send the draft")):
            self.assertIsNone(hq.question_hint(s, p), s)

    def test_a_long_result_line_is_kept_whole_and_an_old_cut_copy_is_the_same_result(self):
        line = "HQ-RESULT: done — " + "word " * 120 + "https://example.com/pull/1"
        self.assertTrue(hq.same_result_line(hq.clip(line, 300), line))
        self.assertTrue(hq.same_result_line(line, line))
        self.assertFalse(hq.same_result_line("HQ-RESULT: done — other", line))
        self.assertFalse(hq.same_result_line(None, line))
        self.assertGreater(hq.RESULT_LINE_MAX, len(line))

    def test_review_path_replaces_the_default_review_sentence(self):
        self.policy({"repo": {"web": {"merge_own": True, "review_path": "Over 5 files: full review."}, "api": {"merge_own": True}}})
        self.assertIn("Over 5 files: full review.", hq.merge_own_text("web"))
        self.assertNotIn("review your own diff once", hq.merge_own_text("web"))
        self.assertIn("review your own diff once", hq.merge_own_text("api"))
        self.assertTrue(hq.policy_problems({"repo": {"web": {"review_path": 5}}}))


if __name__ == "__main__":
    unittest.main()
