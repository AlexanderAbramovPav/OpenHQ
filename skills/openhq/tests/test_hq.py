"""Offline tests for hq.py: classifier on a synthetic Orca fixture plus edge cases.

Run: python3 -m unittest discover -s skills/openhq/tests -v
"""
import argparse
import contextlib
import inspect
import copy
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
_KIT = HERE.parents[2]  # the kit checkout; an installed copy (~/.claude/skills/openhq/tests) uses the installed guards
_GUARDS = _KIT / "templates" / "briefs" if (_KIT / "templates" / "briefs").is_dir() else Path.home() / ".claude" / "openhq"
_ISO = __import__("tempfile").mkdtemp(prefix="hq-test-")  # never read the user's real home, policy or state
os.environ.update(OPENHQ_HOME=f"{_ISO}/home", OPENHQ_REPO="openhq", OPENHQ_POLICY=f"{_ISO}/home/policy.toml", OPENHQ_STATE=f"{_ISO}/state",
                  OPENHQ_GUARD_DIR=str(_GUARDS), OPENHQ_LANG="en", OPENHQ_MEMORY_DIR=f"{_ISO}/memory",
                  OPENHQ_PROTECTED=f"{Path.home()}/code:{_ISO}/notes")
os.environ.pop("OPENHQ_DRY_RUN", None)
# the engine fails closed without a policy file (brief, no auto-cleanup); most tests describe the full-autonomy
# engine, so they run against an explicit policy that says so (FailClosedPolicy covers the missing-file case)
Path(f"{_ISO}/home").mkdir(parents=True, exist_ok=True)
Path(f"{_ISO}/home/policy.toml").write_text('[default]\nautonomy = "full"\n\n[auto_cleanup]\nenabled = true\n\n'
                                           '[adapters]\ngithub = true\n')
sys.path.insert(0, str(HERE.parent / "scripts"))
import hq  # noqa: E402

TEMPLATE_POLICY = _KIT / "templates" / "home" / "policy.toml"  # kit checkout only
# `snapshot` / `ack` spawn a detached auto-cleanup when none ran for 2 h: never from a test (a real `hq.py
# auto-cleanup` would talk to the live Orca); CleanupThroughput tests the real catch-up through _REAL_CATCHUP
_REAL_CATCHUP = hq.auto_cleanup_catchup
_REAL_POPEN = hq._popen_auto_cleanup
_REAL_WATCHDOG_SLOTS = hq.watchdog_slots  # TempState stubs it; WatchdogSlots uses the real one
hq.FOLLOWUP_REQUIRE_EVENT = False  # fixtures that predate the dated-event rule; FollowupDate tests it on
_SPAWN_PATCHES = [mock.patch.object(hq, "auto_cleanup_catchup", lambda *a, **k: False),
                  mock.patch.object(hq, "_popen_auto_cleanup",
                                    mock.Mock(side_effect=AssertionError("a test reached the real auto-cleanup spawn"))),
                  mock.patch.object(hq, "_cleanup_sleep", lambda s: None)]  # waits between removals: never real


def setUpModule():
    for p in _SPAWN_PATCHES:
        p.start()


def tearDownModule():
    for p in _SPAWN_PATCHES:
        p.stop()


FIXTURE = json.loads((HERE / "fixtures" / "sample-orca.json").read_text())
NOW = FIXTURE["now_ms"]
SELF_PANE = "db22491a-c322-4b7c-8b0c-0045d96d2e00:80dbefc0-6109-41ee-8eba-644d30a8bca4"

PERMISSION_SCREEN = [
    "⏺ Removing temp dir",
    " Bash command",
    " rm -rf ./junk",
    " Do you want to proceed?",
    " ❯ 1. Yes",
    "   2. Yes, and always allow access to /tmp/x from this project",
    "   3. Yes, and switch to auto mode · auto mode handles these prompts for you",
    "   4. No",
    " Esc to cancel · Tab to amend",
]
QUESTION_SCREEN = [
    " ☐ Color", "Which color do you prefer?", "❯ 1. red", "     Red", "  2. blue", "     Blue",
    "  3. Type something.", "  4. Chat about this", "Enter to select · ↑/↓ to navigate · Esc to cancel",
]
IDLE_AFTER_DENIAL = [
    "  ⎿  Interrupted · What should Claude do instead?", "─" * 40, "❯", "─" * 40, "  [Sonnet 5.5] │ hq-eval",
]
RUNNING_TOOL = [
    "⏺ Running a 120-second Python sleep · 35s", '  ⎿  $ python3 -c "import time; time.sleep(120)" (25s)',
    "     (ctrl+b to run in background)", "✽ Calculating… (27s · ↓ 120 tokens)", "─" * 40, "❯", "─" * 40,
]
USER_TYPING = ["✻ Baked for 2s · done 5:42 PM", "─" * 40, "❯ please also update the", "─" * 40]


class Fixture(hq.FixtureSource):
    def __init__(self, data):
        self.d = data


FULL_POLICY = {"default": {"autonomy": "full"}, "auto_cleanup": {"enabled": True}, "adapters": {"github": True}}  # the engine's tests: full autonomy


def snapshot(data=None, state=None, **kw):
    hq._clock["now"] = data["now_ms"] if data else NOW
    with mock.patch.dict(os.environ, {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}):
        state = {} if state is None else state
        kw.setdefault("policy", FULL_POLICY)
        snap = hq.collect(Fixture(data or FIXTURE), state=state, **kw)
        hq.merge_updates(state, snap["_updates"])  # what the CLI commands persist after each collect
        return snap


def with_waiting_agent(screen, tool="Bash", tool_input="rm -rf ./junk", state="waiting"):
    """The live fixture with one agent switched to waiting and a given screen."""
    data = copy.deepcopy(FIXTURE)
    wt = next(w for w in data["worktrees"] if w["displayName"] == "Checkout flow redesign")
    agent = next(a for a in wt["agents"] if a["state"] == "done")
    agent.update(state=state, toolName=tool, toolInput=tool_input,
                 mainAgent={"state": state, "stateStartedAt": NOW - 60_000})
    term = next(t for t in data["terminals"] if f"{t['tabId']}:{t['leafId']}" == agent["paneKey"])
    data["screens"][term["handle"]] = {"tail": screen, "draft": None}
    return data, agent, term


def items(snap, kind=None, workspace=None):
    return [i for i in snap["attention"]
            if (kind is None or i["kind"] == kind) and (workspace is None or i["workspace"] == workspace)]


class ClassifierOnLiveFixture(unittest.TestCase):
    def test_self_pane_is_never_reported(self):
        snap = snapshot()
        self.assertFalse(items(snap, workspace="willow"))
        self.assertFalse(any(a["handle"] == "term_ef066ca4-e3d3-45dd-9948-9a3ab0b5802e"
                             for w in snap["workspaces"] for a in w["agents"]))

    def test_monitoring_agent_is_not_stuck(self):
        # live row: state=working, workingMode=monitoring, mainAgent.state=done (a background monitor)
        snap = snapshot()
        self.assertFalse(items(snap, "stuck"))
        self.assertEqual(snap["counts"]["agents"]["monitoring"], 1)

    def test_agent_rows_without_a_terminal_are_history(self):
        snap = snapshot()
        hotfix = next(w for w in snap["workspaces"] if w["workspace"] == "hotfix-3")
        self.assertEqual(hotfix["agents"], [])
        self.assertEqual(hotfix["history_agents"], 5)
        self.assertFalse(items(snap, "finished_unseen", "hotfix-3"))

    def test_orphaned_terminals_do_not_count_as_open(self):
        snap = snapshot()
        genui = next(w for w in snap["workspaces"] if w["workspace"] == "web/signup-validation")
        self.assertEqual((genui["attached_terminals"], genui["orphaned_terminals"]), (0, 5))

    def test_first_run_does_not_flood_with_old_finished_turns(self):
        old_done = [i for i in items(snapshot(), "finished_unseen")
                    if (NOW - int(i["key"].rsplit(":", 1)[1])) > hq.FIRST_RUN_BASELINE_H * 3_600_000]
        self.assertEqual(old_done, [])


class Acknowledgement(unittest.TestCase):
    def test_finished_turn_disappears_once_acked(self):
        first = items(snapshot(state={"acked": []}), "finished_unseen")
        self.assertTrue(first)
        acked = {"acked": [i["key"] for i in first]}
        self.assertEqual(items(snapshot(state=acked), "finished_unseen"), [])

    def test_pr_items_stay_listed_but_stop_being_new(self):
        data = copy.deepcopy(FIXTURE)
        wt = next(w for w in data["worktrees"] if w["displayName"] == "web/rate-limit-banner")
        data["pr"][wt["path"]] = {"number": 4772, "state": "OPEN", "reviewDecision": "CHANGES_REQUESTED",
                                  "mergeStateStatus": "DIRTY", "url": "u", "statusCheckRollup": [
                                      {"name": "Lint", "conclusion": "FAILURE"}]}
        first = items(snapshot(data, state={"acked": []}), workspace="web/rate-limit-banner")
        self.assertEqual({i["kind"] for i in first}, {"ci_failed", "changes_requested", "conflicts", "forgotten"})
        self.assertTrue(all(i["new"] for i in first))
        again = items(snapshot(data, state={"acked": [i["key"] for i in first]}), workspace="web/rate-limit-banner")
        self.assertEqual(len(again), 4)
        self.assertFalse(any(i["new"] for i in again))

    def test_cached_pr_state_survives_a_no_pr_poll(self):
        data = copy.deepcopy(FIXTURE)
        wt = next(w for w in data["worktrees"] if w["displayName"] == "web/rate-limit-banner")
        data["pr"][wt["path"]] = {"number": 4772, "state": "OPEN", "reviewDecision": "CHANGES_REQUESTED",
                                  "url": "u", "statusCheckRollup": []}
        state = {"acked": []}
        snapshot(data, state=state)
        data["pr"] = {}
        self.assertTrue(items(snapshot(data, state=state, with_pr=False), "changes_requested"))


class WaitingAgents(unittest.TestCase):
    def test_permission_dialog_is_needs_input_and_destructive(self):
        data, agent, term = with_waiting_agent(PERMISSION_SCREEN)
        [item] = items(snapshot(data), "needs_input")
        self.assertEqual(item["handle"], term["handle"])
        self.assertIn("the user decides", item["why"])

    def test_question_menu_is_parsed(self):
        data, *_ = with_waiting_agent(QUESTION_SCREEN, tool="AskUserQuestion", tool_input="")
        snap = snapshot(data)
        [item] = items(snap, "needs_input")
        self.assertEqual(item["why"], "asks you a question")
        row = next(a for w in snap["workspaces"] for a in w["agents"] if a["state"] == "waiting")
        self.assertTrue(row["menu"]["2"].startswith("blue"))

    def test_stale_waiting_with_idle_screen_is_done(self):
        # a denied permission fires no hook: Orca keeps `waiting`, the screen shows an idle prompt
        data, *_ = with_waiting_agent(IDLE_AFTER_DENIAL)
        snap = snapshot(data)
        self.assertFalse(items(snap, "needs_input"))
        self.assertEqual(snap["counts"]["agents"]["waiting"], 0)

    def test_stale_waiting_with_spinner_is_working(self):
        # an approved long tool: Orca keeps `waiting` while the tool runs
        data, *_ = with_waiting_agent(RUNNING_TOOL)
        snap = snapshot(data)
        self.assertFalse(items(snap, "needs_input"))
        row = next(a for w in snap["workspaces"] for a in w["agents"] if a.get("note"))
        self.assertEqual(row["state"], "working")


def send_args(**kw):
    base = dict(terminal="term_x", text=None, enter=False, interrupt=False, force=False)
    return SimpleNamespace(**{**base, **kw})


TERM = {"handle": "term_x", "connected": True, "writable": True, "orphaned": False, "lastOutputAt": None}
WAITING = {"state": "waiting", "mainAgent": {"state": "waiting"}, "toolName": "Bash", "toolInput": "rm -rf ./junk",
           "prompt": "[from OpenHQ] Task T9: read the brief"}  # a session HQ started
SAFE_WAITING = {**WAITING, "toolInput": "touch marker.txt"}
DONE = {"state": "done", "mainAgent": {"state": "done"}}


class SendPreflight(unittest.TestCase):
    def check(self, agent, screen, **kw):
        hq._clock["now"] = NOW
        return hq.preflight(send_args(**kw), TERM, agent, {"tail": screen, "draft": None})

    def test_destructive_approval_escalates(self):
        self.assertTrue(self.check(WAITING, PERMISSION_SCREEN, text="1").startswith("ESCALATE"))

    def test_model_switch_dialog_is_recognised_and_follows_the_switch_policy(self):
        # Claude Code's "Switch model?" has no esc/enter hint line: a bare "1" was once refused as "no dialog"
        def screen(target):
            return ["* Worked for 1m 32s", "_" * 40, "   Switch model?",
                    "   Your next response will be slower and use more tokens",
                    f"   This conversation is cached for the current model. Switching to {target} means the full "
                    "history gets re-read.", f"   > 1. Yes, switch to {target}", "     2. No, go back"]
        pol = {"autonomy": "full", "escalate": None, "switch_model_to": ("big",), "switch_model_never": ("advisor",)}
        ours = {**DONE, "prompt": WAITING["prompt"]}  # a session HQ started

        def check(target, text="1", agent=ours, **kw):
            hq._clock["now"] = NOW
            return hq.preflight(send_args(text=text, **kw), TERM, agent, {"tail": screen(target), "draft": None}, pol)
        self.assertTrue(check("Big 5", agent=DONE).startswith("ESCALATE"))  # not HQ's session: the user answers
        self.assertTrue(hq.dialog_open(screen("Big 5")))
        self.assertIsNone(check("Big 5"))
        self.assertIsNone(check("Advisor 2", text="2"))  # "No, go back" is always fine
        self.assertIn("switch_model_never", check("Advisor 2"))
        self.assertIn("switch_model_never", check("Advisor 2", force=True))  # --force never adds a banned model
        self.assertIn("switch_model_to", check("Small 5"))
        self.assertIsNone(check("Small 5", force=True))
        self.assertIn("exactly one option key", check("Big 5", enter=True))
        self.assertIn("switch_model_to", self.check(ours, screen("Big 5"), text="1"))  # no policy: the user decides
        # the title scrolled up out of the live bottom: no dialog any more
        self.assertFalse(hq.dialog_open(screen("Big 5")[2:3] + ["x"] * 8))
        # a stray "Switch model?" line above a real permission dialog never bypasses the permission checks
        mixed = ["   Switch model?"] + PERMISSION_SCREEN[-6:]
        self.assertIn("one-time", self.check(SAFE_WAITING, mixed, text="3", force=True))
        self.assertTrue(self.check(WAITING, mixed, text="1").startswith("ESCALATE"))
        self.assertEqual(hq.policy_for("x", {"repo": {"x": {"switch_model_to": ["Big", " "]}}})["switch_model_to"],
                         ("big",))

    def test_outbound_calls_and_every_push_escalate(self):
        merge = {**WAITING, "toolInput": "gh pr merge 4953 --squash"}
        self.assertTrue(self.check(merge, PERMISSION_SCREEN, text="1").startswith("ESCALATE"))
        push = {**WAITING, "toolInput": "git push origin web/feature"}
        screen = [l.replace("rm -rf ./junk", "git push origin web/feature") for l in PERMISSION_SCREEN]
        self.assertTrue(self.check(push, screen, text="1").startswith("ESCALATE"))

    def test_dialogs_of_sessions_hq_did_not_start_go_to_the_user(self):
        own = {**SAFE_WAITING, "prompt": "help me with this"}
        safe = [l.replace("rm -rf ./junk", "touch marker.txt") for l in PERMISSION_SCREEN]
        self.assertIn("did not start", self.check(own, safe, text="1"))
        self.assertIsNone(self.check(own, safe, text="1", user_asked=True))
        self.assertIsNone(self.check(own, safe, text="\x1b"))  # declining is always allowed

    def test_declining_a_destructive_call_is_allowed(self):
        self.assertIsNone(self.check(WAITING, PERMISSION_SCREEN, text="4"))
        self.assertIsNone(self.check(WAITING, PERMISSION_SCREEN, text="\x1b"))

    def test_permanent_grants_are_refused(self):
        safe = [l.replace("rm -rf ./junk", "touch marker.txt") for l in PERMISSION_SCREEN]
        self.assertIn("one-time", self.check(SAFE_WAITING, safe, text="2"))
        self.assertIn("one-time", self.check(SAFE_WAITING, safe, text="3"))
        self.assertIn("one-time", self.check(SAFE_WAITING, safe, text="3", force=True))  # force never grants
        self.assertIsNone(self.check(SAFE_WAITING, safe, text="1"))

    def test_bare_keystroke_without_a_dialog_is_refused(self):
        self.assertIn("no dialog", self.check(WAITING, IDLE_AFTER_DENIAL, text="1"))

    def test_prompt_to_stale_waiting_but_idle_agent_is_allowed(self):
        self.assertIsNone(self.check(WAITING, IDLE_AFTER_DENIAL, text="continue", enter=True))

    def test_user_typing_blocks_a_prompt(self):
        self.assertIn("input line", self.check(DONE, USER_TYPING, text="hi", enter=True))

    def test_draft_alone_does_not_block_preflight(self):
        # Claude's suggestion lands in `draft` after most turns; send probes it (TypedPrompt) instead
        hq._clock["now"] = NOW
        res = hq.preflight(send_args(text="hi", enter=True), TERM, DONE,
                           {"tail": IDLE_AFTER_DENIAL, "draft": "ls hq-eval-blue.txt"})
        self.assertIsNone(res)

    def test_on_screen_suggestion_after_nbsp_does_not_block(self):
        # verified live: Claude's suggested next prompt rendered as "❯\xa0go 4" with draft=None
        screen = ["✻ Cooked for 37s · done 5:53 PM", "─" * 40, "❯\xa0go 4", "─" * 40]
        self.assertIsNone(self.check(DONE, screen, text="hi", enter=True))

    def test_mid_turn_needs_interrupt(self):
        self.assertIn("mid-turn", self.check(SAFE_WAITING, RUNNING_TOOL, text="stop", enter=True))
        self.assertIsNone(self.check(SAFE_WAITING, RUNNING_TOOL, interrupt=True))

    def test_force_skips_judgement_but_not_liveness(self):
        self.assertIsNone(self.check(WAITING, PERMISSION_SCREEN, text="1", force=True))
        hq._clock["now"] = NOW
        gone = {**TERM, "connected": False, "writable": False}
        self.assertIn("not connected", hq.preflight(send_args(text="1", force=True), gone, WAITING,
                                                    {"tail": PERMISSION_SCREEN, "draft": None}))


class ReviewRegressions(unittest.TestCase):
    """One test per finding of an early code review."""

    SAFE = [l.replace("rm -rf ./junk", "touch marker.txt") for l in PERMISSION_SCREEN]

    def check(self, agent, screen, term=TERM, **kw):
        hq._clock["now"] = NOW
        return hq.preflight(send_args(**kw), term, agent, {"tail": screen, "draft": None})

    def test_only_an_exact_option_key_passes_an_open_dialog(self):
        for kw in ({"text": "22"}, {"text": "2 please", "enter": True}, {"text": "ok go", "enter": True},
                   {"text": "1", "enter": True}):
            self.assertIsNotNone(self.check(SAFE_WAITING, self.SAFE, **kw), kw)

    def test_session_wide_and_wrapped_grants_are_refused(self):
        edit = [" Do you want to make this edit to a.py?", " ❯ 1. Yes",
                " 2. Yes, allow all edits during this session (shift+tab)", " 3. No", " Esc to cancel"]
        self.assertIsNotNone(self.check(SAFE_WAITING, edit, text="2"))
        wrapped = [" Do you want to proceed?", " ❯ 1. Yes", "   2. Yes, and", "      always allow access to /x",
                   "   3. No", " Esc to cancel · Tab to amend"]
        self.assertIsNotNone(self.check(SAFE_WAITING, wrapped, text="2"))

    def test_question_options_mentioning_always_or_switch_are_answerable(self):
        ask = {"state": "waiting", "mainAgent": {"state": "waiting"}, "toolName": "AskUserQuestion", "toolInput": "",
               "prompt": WAITING["prompt"]}
        menu = ["Which database?", "❯ 1. Switch to Postgres", "  2. Always use SQLite", "Enter to select · Esc to cancel"]
        self.assertIsNone(self.check(ask, menu, text="1"))
        plan = {**ask, "toolName": "ExitPlanMode"}
        plan_menu = ["Would you like to proceed?", "❯ 1. Yes, and auto-accept edits", "  2. Yes, and manually approve edits",
                     "  3. No, keep planning", "Enter to select · Esc to cancel"]
        self.assertIsNotNone(self.check(plan, plan_menu, text="1"))

    def test_pane_without_an_agent_is_refused(self):
        shell = ["~/repo main", "❯", "─" * 10]
        self.assertIn("no agent", self.check(None, shell, text="[from OpenHQ] fix CI", enter=True))

    def test_stray_angle_bracket_in_output_is_not_the_input_line(self):
        out = ["> quoted text from a log", "some more output"]
        self.assertIsNone(hq.composer_text(out))

    def test_destructive_patterns(self):
        for cmd in ["rm -r -f x", "rm --recursive --force x", "rm -r build", "git push origin +main",
                    "find . -name '*.pyc' -delete", "git checkout -- .", "git stash drop", "git restore ."]:
            self.assertTrue(hq.risky(cmd), cmd)
        for cmd in ["rm notes.txt", "npm test", "gh pr view 3", "gh api repos/o/r/pulls", "curl -s https://x.dev/a.json"]:
            self.assertFalse(hq.risky(cmd), cmd)

    def test_dialog_text_on_screen_is_checked_when_tool_input_is_missing(self):
        blind = {**WAITING, "toolInput": None}
        self.assertTrue(self.check(blind, PERMISSION_SCREEN, text="1").startswith("ESCALATE"))

    def test_first_run_baseline_persists(self):
        state = {}
        first = items(snapshot(state=state), "finished_unseen")
        state["acked"] = {i["key"]: 0 for i in first}
        self.assertEqual(items(snapshot(state=state), "finished_unseen"), [])

    def test_ack_trims_oldest_not_alphabetical(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(hq, "STATE_DIR", Path(d)), mock.patch.object(hq, "STATE_FILE", Path(d) / "s.json"), \
                mock.patch.object(hq, "MAX_ACKED", 3):
            with hq.locked_state() as st:
                st["acked"] = {"zz:1": 0, "zz:2": 0, "zz:3": 0}
                st["snapshots"] = {"7": ["ci_failed:a:1"]}
                st["last_snapshot_id"] = "7"
            with mock.patch("builtins.print"):
                hq.cmd_ack(SimpleNamespace(snapshot=None))
            self.assertIn("ci_failed:a:1", hq.load_state()["acked"])
            self.assertNotIn("zz:1", hq.load_state()["acked"])

    def test_pr_keys_change_with_head_and_review_round(self):
        data = copy.deepcopy(FIXTURE)
        wt = next(w for w in data["worktrees"] if w["displayName"] == "web/rate-limit-banner")
        pr = {"number": 9, "state": "OPEN", "reviewDecision": "CHANGES_REQUESTED", "url": "u", "headRefOid": "aaa",
              "latestReviews": [{"state": "CHANGES_REQUESTED", "submittedAt": "2026-10-01T00:00:00Z"}],
              "statusCheckRollup": [{"name": "Lint", "conclusion": "FAILURE"}]}
        data["pr"][wt["path"]] = pr
        k1 = {i["kind"]: i["key"] for i in items(snapshot(data), workspace="web/rate-limit-banner")}
        pr.update(headRefOid="bbb", latestReviews=[{"state": "CHANGES_REQUESTED", "submittedAt": "2026-10-09T00:00:00Z"}])
        k2 = {i["kind"]: i["key"] for i in items(snapshot(data), workspace="web/rate-limit-banner")}
        self.assertNotEqual(k1["ci_failed"], k2["ci_failed"])
        self.assertNotEqual(k1["changes_requested"], k2["changes_requested"])

    def test_gh_errors_are_reported_and_not_cached(self):
        data = copy.deepcopy(FIXTURE)
        wt = next(w for w in data["worktrees"] if w["displayName"] == "web/rate-limit-banner")
        data["pr"][wt["path"]] = {"error": "API rate limit exceeded"}
        state = {}
        snap = snapshot(data, state=state)
        self.assertTrue(any("rate limit" in e for e in snap["errors"]))
        self.assertNotIn(wt["path"], state.get("pr_cache", {}))


class FakeComposer:
    """Mimics Claude Code's input line as verified live: typing replaces a suggestion, appends to typed text."""

    def __init__(self, suggestion="", typed="", wrap_at=0, garble=False, drop=False):
        self.suggestion, self.typed, self.submitted = suggestion, typed, None
        # Orca's soft-wrap line break; stray characters after our text; our text never landing
        self.wrap_at, self.garble, self.drop = wrap_at, garble, drop

    def screen(self, handle):
        draft = self.typed or self.suggestion or None
        if draft and self.wrap_at:
            draft = "\n".join(draft[i:i + self.wrap_at] for i in range(0, len(draft), self.wrap_at))
        if draft and self.garble:
            draft += " ~x"
        return {"tail": ["✻ done", "─" * 10, "❯", "─" * 10], "draft": draft}

    def key(self, data):
        if data == "\r":
            self.submitted = self.typed
        elif self.drop and set(data) != {"\x7f"}:
            pass
        elif set(data) == {"\x7f"}:
            self.typed = self.typed[: -len(data)]
        else:
            self.typed += data
        return True


class TypedPrompt(unittest.TestCase):
    def setUp(self):
        self.sleep = mock.patch.object(hq.time, "sleep")
        self.sleep.start()

    def tearDown(self):
        self.sleep.stop()

    def test_suggestion_is_replaced_and_prompt_submitted(self):
        c = FakeComposer(suggestion="ls hq-eval-blue.txt")
        ok, _ = hq.typed_prompt("h", "[from OpenHQ] continue", src=c, key=c.key)
        self.assertTrue(ok)
        self.assertEqual(c.submitted, "[from OpenHQ] continue")

    def test_a_soft_wrapped_draft_still_counts_as_our_text(self):
        # Orca's draft holds a line break where the pane wraps a long prompt (8 failed sends)
        c = FakeComposer(suggestion="ls x", wrap_at=20)
        text = "[from OpenHQ] commit the api-contract.md fix (owner via HQ: decision 52)"
        ok, _ = hq.typed_prompt("h", text, src=c, key=c.key)
        self.assertTrue(ok)
        self.assertEqual(c.submitted, text)

    def test_a_mismatch_deletes_what_hq_typed_so_a_retry_starts_clean(self):
        c = FakeComposer(suggestion="ls x", garble=True)
        ok, why = hq.typed_prompt("h", "[from OpenHQ] continue", src=c, key=c.key)
        self.assertFalse(ok)
        self.assertIsNone(c.submitted)
        self.assertEqual(c.typed, "")
        self.assertIn("deleted what HQ typed", why)

    def test_text_that_never_landed_deletes_nothing(self):
        c = FakeComposer(typed="please also fix ", drop=True)
        ok, why = hq.typed_prompt("h", "[from OpenHQ] continue", src=c, key=c.key)
        self.assertFalse(ok)
        self.assertEqual(c.typed, "please also fix ")
        self.assertIn("without HQ's text", why)

    def test_users_draft_is_restored_and_nothing_submitted(self):
        c = FakeComposer(typed="please also fix ")
        ok, why = hq.typed_prompt("h", "[from OpenHQ] continue", src=c, key=c.key)
        self.assertFalse(ok)
        self.assertIsNone(c.submitted)
        self.assertEqual(c.typed, "please also fix ")
        self.assertIn("user's text", why)


# A long prompt scrolls Claude's input box: its top border becomes «↑ N more», no ❯ line is on screen, and Orca's
# draft reads ''. The footer rows are a status line, a context line and the mode line.
RULE80 = "─" * 80
SCROLLED_VISIBLE = ["  change alone (text files and its tests, both locales) on a fresh",
                    "  branch from main, open its own small PR, merge it first, verify",
                    "  the banner on staging, and tell HQ when it is live; the login fix then follows",
                    "  in its own PR. If both are ready together, ship them together as planned."]
SCROLLED_FOOTER = [RULE80,
                   "  [Model 1.0] │ banner-text git:(banner-text)",
                   "  Context ██░░░░░░░░ 15% │ Usage ████░░░░░░ 44% (resets in 1h 55m)",
                   "  ⏵⏵ auto mode on · 1 shell"]
SCROLLED_SCREEN = (["✻ Worked for 1m 12s · 1 shell still running",
                    "─── ↑ 5 more " + "─" * 67]
                   + SCROLLED_VISIBLE + SCROLLED_FOOTER)
SCROLLED_TEXT = ("[from OpenHQ] Task T7: the banner text change can go first. Ship the banner text "
                 "change alone (text files and its tests, both locales) on a fresh branch from main, open its "
                 "own small PR, merge it first, verify the banner on staging, and tell HQ when it is live; the "
                 "login fix then follows in its own PR. If both are ready together, ship them together as planned.")
IDLE_BOX = ["✻ Worked for 1m 12s", RULE80, "❯\xa0commit and push", RULE80, "  ⏵⏵ auto mode on"]
# Orca blanks a detected box to a bare ❯ and returns its text as `draft`: the tail stays like this before and after
# typing, only the draft changes.
BLANKED_TAIL = ["✻ Worked for 17m 15s", RULE80, "❯", RULE80, "  [Model 1.0] │ docs-rules git:(docs/rules)",
                "  Context ██░░░░░░░░ 22%", "  ⏵⏵ auto mode on (shift+tab to cycle)"]
LEFTOVER_RELAY = ("[from OpenHQ] Task T7: info for your task. The quoted words cover the docs text only. If the "
                  "README line change makes the guard ask for the owner's word, do not force it: leave that one change "
                  "out of this PR and put it in the report as a NEXT line, so the docs part can merge.")
# HQ's relay above folded by Claude into a placeholder, its visible tail twice (joined at Claude's cursor)
LEFTOVER_DRAFT = ("[Pasted text #2] text only. If the README line change makes the guard ask for the owner's word, do "
                  "not force it: leave that one change out of\nthis PR and put it in the report as a NEXT line, so the "
                  "docs part can merge. text only. If the README line change makes the guard ask for the owner's word,"
                  " do not force it: leave that one change out of this PR and put it in the report as a NEXT line, so "
                  "the docs part can merge.")
LEFTOVER_AFTER = LEFTOVER_DRAFT[:200] + "[from OpenHQ] Read the last block of ~/hq/T7-notes.md and do it." \
    + LEFTOVER_DRAFT[200:]
POINTER_7 = "[from OpenHQ] Read the last block of ~/hq/T7-notes.md and do it."
FOLD_DRAFT = ("[Pasted text #1] text only. If the README line change makes the guard ask for the owner's word, do not "
              "force it: leave that one change out of\nthis PR and put it in the report as a NEXT line, so the docs "
              "part can merge.")


class ScrolledComposer:
    """Claude's box after a long typed prompt: Orca's draft reads '' (or a folded paste) and the box scrolls."""

    def __init__(self, after_draft="", after_tail=None):
        self.typed, self.keys, self.after_draft = "", [], after_draft
        self.after_tail = SCROLLED_SCREEN if after_tail is None else after_tail

    def screen(self, handle):
        if not self.typed:
            return {"tail": IDLE_BOX, "draft": "commit and push"}
        return {"tail": self.after_tail, "draft": self.after_draft}

    def key(self, data):
        self.keys.append(data)
        if data not in ("\r",) and set(data) != {"\x7f"}:
            self.typed += data
        return True


class SendReadback(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(hq.time, "sleep")
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(hq._clock.__setitem__, "now", None)

    def test_a_scrolled_box_is_read_where_the_prompt_line_check_sees_nothing(self):
        self.assertIsNone(hq.composer_text(SCROLLED_SCREEN))  # the old «no input line» refusal
        kind, vis = hq.input_box(SCROLLED_SCREEN)
        self.assertEqual(kind, "scrolled")
        self.assertTrue(vis.startswith("change alone") and vis.endswith("as planned."))
        self.assertTrue(hq.input_box_holds((kind, vis), SCROLLED_TEXT))
        self.assertFalse(hq.input_box_holds((kind, vis), SCROLLED_TEXT + " One more line."))  # not its tail
        self.assertFalse(hq.input_box_holds(("scrolled", "as planned."), SCROLLED_TEXT))  # too short to prove it
        # the box's bottom scrolled out too (cursor not at the end): nothing is read
        self.assertIsNone(hq.input_box(SCROLLED_SCREEN[:6] + ["───── ↓ 2 more ───"] + SCROLLED_FOOTER))
        self.assertEqual(hq.input_box(IDLE_BOX), ("full", ""))  # Claude's grey suggestion is no text
        full = ["x", RULE80, "❯ [from OpenHQ] please also", "  check the banner", RULE80, "  ⏵⏵ auto mode on"]
        self.assertEqual(hq.input_box(full), ("full", "[from OpenHQ] please also check the banner"))
        self.assertTrue(hq.input_box_holds(hq.input_box(full), "please also check the banner"))  # marker added
        self.assertFalse(hq.input_box_holds(hq.input_box(full), "check the banner"))  # the box holds more: a draft

    def test_typed_prompt_accepts_the_scrolled_tail_and_presses_enter_once(self):
        c = ScrolledComposer()
        ok, how = hq.typed_prompt("h", SCROLLED_TEXT, src=c, key=c.key)
        self.assertTrue(ok, how)
        self.assertIn("scrolled input box", how)
        self.assertEqual(c.keys, [SCROLLED_TEXT, "\r"])  # typed once, Enter once, nothing deleted

    def test_typed_prompt_accepts_a_folded_paste_only_with_our_tail(self):
        for draft in ("[Pasted text #1]", "[Pasted text #2] ship them together as planned."):
            c = ScrolledComposer(after_draft=draft, after_tail=IDLE_BOX)
            ok, how = hq.typed_prompt("h", SCROLLED_TEXT, src=c, key=c.key)
            self.assertTrue(ok, (draft, how))
            self.assertEqual(c.keys[-1], "\r")
        c = ScrolledComposer(after_draft="[Pasted text #1] and my own words", after_tail=IDLE_BOX)
        ok, how = hq.typed_prompt("h", SCROLLED_TEXT, src=c, key=c.key)
        self.assertFalse(ok)
        self.assertNotIn("\r", c.keys)
        self.assertFalse(hq.paste_holds("[Pasted text #1] [Pasted text #2]", SCROLLED_TEXT))
        self.assertFalse(hq.paste_holds("[Pasted text #1] " + SCROLLED_TEXT, SCROLLED_TEXT))  # the paste was a draft

    def blanked_composer(self, before, after):
        """A pane whose box Orca detects: the tail never changes (a bare ❯), the draft does."""
        c = ScrolledComposer()
        c.screen = lambda h: {"tail": BLANKED_TAIL, "draft": after if c.typed else before}
        orig = c.key

        def key(data):
            ok = orig(data)
            if set(data) == {"\x7f"}:
                c.typed = c.typed[:-len(data)]  # the backspaces take HQ's text out again
            return ok
        c.key = key
        return c

    def test_a_box_that_holds_a_folded_leftover_gets_nothing_typed(self):
        self.assertEqual((hq.composer_text(BLANKED_TAIL), hq.input_box(BLANKED_TAIL)), ("", ("full", "")))  # blanked
        c = self.blanked_composer(LEFTOVER_DRAFT, LEFTOVER_AFTER)
        with mock.patch.object(hq, "hq_leftover", return_value={"ts": "2026-01-02T03:44:14", "intent": "abc123"}):
            ok, how = hq.typed_prompt("h", POINTER_7, src=c, key=c.key)
        self.assertFalse(ok)
        self.assertEqual(c.keys, [])
        self.assertIn("already holds '[Pasted text #2] text only.", how)
        self.assertIn("HQ's undelivered send of 2026-01-02T03:44:14 (intent abc123)", how)
        self.assertIn("send --interrupt", how)

    def test_a_mid_box_insert_is_deleted_and_never_submitted(self):
        # the same frames without the placeholder (a plain draft could be a grey suggestion, so it is typed): HQ's
        # text lands at the cursor, mid-box; the read-back deletes exactly what HQ typed and presses no Enter
        strip = lambda d: hq.PASTE_HOLDER_RE.sub("", d).strip()  # noqa: E731
        before, after = strip(LEFTOVER_DRAFT), strip(LEFTOVER_AFTER)
        self.assertIsNone(hq.draft_text_refusal("h", before))
        c = self.blanked_composer(before, after)
        ok, how = hq.typed_prompt("h", POINTER_7, src=c, key=c.key)
        self.assertFalse(ok)
        self.assertEqual(c.keys, [POINTER_7, "\x7f" * len(POINTER_7)])
        self.assertIn("deleted what HQ typed", how)

    def test_the_rendered_box_decides_only_without_a_draft(self):
        text = "[from OpenHQ] T7: rebase on main and report again."
        for draft_after, accepted in (("", True), (None, True), ("old words " + text, False)):
            c = ScrolledComposer()
            c.screen = lambda h, d=draft_after: ({"tail": IDLE_BOX, "draft": "commit and push"} if not c.typed else
                                                 {"tail": IDLE_BOX[:2] + ["❯ " + c.typed] + IDLE_BOX[3:], "draft": d})
            ok, how = hq.typed_prompt("h", text, src=c, key=c.key)
            self.assertEqual(ok, accepted, (draft_after, how))
            self.assertEqual("\r" in c.keys, accepted)

    def test_draft_text_refusal_reads_folds_and_hqs_marker_only(self):
        self.assertIsNone(hq.draft_text_refusal("h", None))
        self.assertIsNone(hq.draft_text_refusal("h", "commit and push"))  # a grey suggestion reads like this
        with mock.patch.object(hq, "hq_leftover", return_value=None):
            why = hq.draft_text_refusal("h", FOLD_DRAFT)
            self.assertIn("[Pasted text #1]", why)
            self.assertIn("may be the owner's", why)
            self.assertIsNone(hq.draft_text_refusal("h", "[from OpenHQ] Task T1: half a relay"))  # may be a suggestion
        with mock.patch.object(hq, "hq_leftover", return_value={"ts": "t", "intent": "i"}):
            self.assertIsNotNone(hq.draft_text_refusal("h", "[from OpenHQ] Task T1: half a relay"))

    def test_hq_leftover_finds_the_undelivered_send_that_left_the_fold(self):
        rows = [{"ts": "2026-01-02T03:44:14", "action": "send", "terminal": "term_a", "text": LEFTOVER_RELAY,
                 "delivered": "no", "intent": "abc123"},
                {"ts": "2026-01-02T03:50:00", "action": "send", "terminal": "term_b", "text": LEFTOVER_RELAY,
                 "delivered": "no", "intent": "other-pane"},
                {"ts": "2026-01-02T05:36:10", "action": "send", "terminal": "term_a", "text": POINTER_7,
                 "delivered": "no", "intent": "def456"}]
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "actions.log"
            log.write_text("".join(json.dumps(r) + "\n" for r in rows))
            self.assertEqual(hq.hq_leftover("term_a", LEFTOVER_DRAFT, log),
                             {"ts": "2026-01-02T03:44:14", "intent": "abc123"})
            self.assertIsNone(hq.hq_leftover("term_c", LEFTOVER_DRAFT, log))  # no send into that pane
            self.assertIsNone(hq.hq_leftover("term_a", "[Pasted text #1] the owner's own unfinished words", log))
            self.assertIsNone(hq.hq_leftover("term_a", "[Pasted text #1]", log))  # nothing visible to compare
        self.assertTrue(hq.covered_by("as a NEXT line, so the docs part can merge. text only. If the README line",
                                      LEFTOVER_RELAY))
        self.assertFalse(hq.covered_by("put it in the report as a NEXT line and my own words", LEFTOVER_RELAY))

    def test_a_retry_whose_draft_is_hqs_text_presses_enter_only(self):
        hq._clock["now"] = NOW
        a = send_args(text=POINTER_7[len("[from OpenHQ] "):], enter=True)  # do_send adds the marker later
        self.assertIsNone(hq.preflight(a, TERM, DONE, {"tail": BLANKED_TAIL, "draft": POINTER_7}))
        self.assertTrue(a.enter_only)
        b = send_args(text=POINTER_7, enter=True)
        self.assertIsNone(hq.preflight(b, TERM, DONE, {"tail": BLANKED_TAIL, "draft": LEFTOVER_DRAFT}))
        self.assertFalse(b.enter_only)  # someone else's text in the box: the typed path judges it
        c = send_args(text="continue", enter=True)  # a grey suggestion equal to a short text: no marker, typed path
        self.assertIsNone(hq.preflight(c, TERM, DONE, {"tail": BLANKED_TAIL, "draft": "continue"}))
        self.assertFalse(c.enter_only)

    def test_typed_prompt_never_types_over_a_box_that_already_holds_text(self):
        c = ScrolledComposer()
        c.screen = lambda h: {"tail": SCROLLED_SCREEN, "draft": "x"}
        ok, how = hq.typed_prompt("h", "[from OpenHQ] other text", src=c, key=c.key)
        self.assertFalse(ok)
        self.assertIn("typed text is showing", how)
        self.assertEqual(c.keys, [])

    def test_a_retry_after_the_false_negative_presses_enter_only(self):
        hq._clock["now"] = NOW
        a = send_args(text=SCROLLED_TEXT[len("[from OpenHQ] "):], enter=True)  # do_send adds the marker later
        self.assertIsNone(hq.preflight(a, TERM, DONE, {"tail": SCROLLED_SCREEN, "draft": None}))
        self.assertTrue(a.enter_only)
        b = send_args(text="something else entirely, long enough to compare", enter=True)
        self.assertIn("no input line", hq.preflight(b, TERM, DONE, {"tail": SCROLLED_SCREEN, "draft": None}))
        self.assertFalse(b.enter_only)
        f = send_args(text=SCROLLED_TEXT, enter=True, force=True)  # --force never types the same text twice either
        self.assertIsNone(hq.preflight(f, TERM, DONE, {"tail": SCROLLED_SCREEN, "draft": None}))
        self.assertTrue(f.enter_only)
        ran = []
        with mock.patch.object(hq, "run", lambda cmd, timeout=0: (ran.append(cmd), (0, "{}", ""))[1]), \
                mock.patch.object(hq, "safe_log", return_value=None):
            code, payload = hq._deliver(a, {"action": "send"}, {"tail": SCROLLED_SCREEN, "draft": None}, DONE)
        self.assertEqual((code, payload["path"], payload["delivered"]), (0, "enter_only", "yes"))
        (cmd,) = ran
        self.assertEqual(cmd[cmd.index("--text") + 1], "\r")
        self.assertNotIn("--enter", cmd)


class Parsing(unittest.TestCase):
    def test_git_status_header(self):
        g = hq.parse_git("## feat...origin/feat [ahead 2, behind 1]\n M a.py\n?? b.py\n")
        self.assertEqual(g, {"dirty": 2, "ahead": 2, "behind": 1, "upstream": True})

    def test_hotfix_and_release_count_as_base_branches(self):
        self.assertTrue(hq.is_base_branch("hotfix"))
        self.assertTrue(hq.is_base_branch("hotfix-3"))
        self.assertFalse(hq.is_base_branch("web/rate-limit-banner"))

    def test_brief_merges_items_per_workspace(self):
        data = copy.deepcopy(FIXTURE)
        wt = next(w for w in data["worktrees"] if w["displayName"] == "web/rate-limit-banner")
        data["pr"][wt["path"]] = {"number": 1, "state": "OPEN", "reviewDecision": "CHANGES_REQUESTED",
                                  "mergeStateStatus": "DIRTY", "url": "u", "statusCheckRollup": []}
        lines = [l for l in hq.brief(snapshot(data)).splitlines() if "rate-limit-banner" in l]
        self.assertEqual(len(lines), 1)
        self.assertIn("CHANGES REQUESTED + CONFLICTS", lines[0])


class TempState(unittest.TestCase):
    """Points hq's state files at a temp dir for tests that go through locked_state()."""

    spawned: list = []

    def _fake_popen(self, cmd, log):
        self.spawned.append(cmd)
        return mock.Mock(pid=4242)

    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(hq, "STATE_DIR", self.tmp),
                        mock.patch.object(hq, "orca_repo_list", return_value=None),  # never the live Orca
                        mock.patch.object(hq, "STATE_FILE", self.tmp / "state.json"),
                        mock.patch.object(hq, "ACTIONS_LOG", self.tmp / "actions.log"),
                        mock.patch.object(hq, "REPORTS_DIR", self.tmp / "reports"),
                        mock.patch.object(hq, "BRIEFS_DIR", self.tmp / "briefs"),
                        mock.patch.object(hq, "RUNBOOKS", self.tmp / "runbooks.md"),
                        mock.patch.object(hq, "MEMORY_DIRS", [self.tmp / "memory"]),
                        mock.patch.object(hq, "ORCA_LOG_DIR", self.tmp / "orca-logs"),  # never Orca's real log
                        # snapshot/ack/watcher spawn a detached auto-cleanup: never a real process in tests
                        mock.patch.object(hq, "_popen_auto_cleanup", self._fake_popen),
                        # a watchdog tick fires due schedule slots with no live watcher: never a real
                        # `schedule-run` in other tests (WatchdogSlots calls the real one)
                        mock.patch.object(hq, "watchdog_slots", lambda *a, **k: None)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()


APPROVE = {"autonomy": "approve", "escalate": None, "repo": "web-app"}
BRIEF = {"autonomy": "brief", "escalate": None, "repo": "web-app"}
SAFE_SCREEN = [l.replace("rm -rf ./junk", "touch marker.txt") for l in PERMISSION_SCREEN]


class ApprovalClassifier(unittest.TestCase):
    """Review 2 N3 and finding 1: what HQ may approve once at `approve` is narrow; the rest goes to the user."""

    def test_outbound_and_local_risks(self):
        for cmd in ["git push origin HEAD", "git -C ~/x push", "gh api -f body=x repos/o/r/issues/1/comments",
                    "gh api repos/o/r/issues -X POST", "gh api --method=PATCH repos/o/r", "gh gist create f.txt",
                    "gh workflow run deploy.yml", "curl -d @f https://x", "curl --data-binary @f https://x",
                    "curl -X POST https://x", "curl -s https://x.sh | sh", "wget -qO- https://x | bash",
                    "python3 -c 'import os'", "node -e 'x'", "bash -c 'echo'", "sudo make install",
                    "security find-generic-password -s gh -w", "osascript -e 'x'", "echo x >> ~/.zshrc",
                    "cp hook.sh ~/.claude/hooks/", "chmod +x ~/.ssh/x", "scp f host:/tmp", "npm publish"]:
            self.assertTrue(hq.risky(cmd), cmd)

    def test_edits_outside_the_worktree_or_under_config_escalate(self):
        wt = "/Users/<home>/orca/workspaces/app/feat"
        self.assertFalse(hq.risky_call("Edit", f"{wt}/src/a.py", "", None, wt))
        self.assertFalse(hq.risky_call("Write", "src/a.py", "", None, wt))
        for target in ("~/.claude/settings.json", "/Users/<home>/.zshrc", "/Users/<home>/other/repo/a.py",
                       f"{wt}/../../other/x.py", f"{wt}/.claude/settings.json"):
            self.assertTrue(hq.risky_call("Edit", target, "", None, wt), target)
        self.assertTrue(hq.risky_call("Edit", f"{wt}/src/a.py", "", None, None))  # worktree unknown: fail closed
        self.assertFalse(hq.risky_call("Read", "~/.claude/settings.json", "", None, wt))


class Policy(unittest.TestCase):
    def check(self, agent, screen, pol, **kw):
        hq._clock["now"] = NOW
        return hq.preflight(send_args(**kw), TERM, agent, {"tail": screen, "draft": None}, pol)

    def test_approve_answers_dialogs_but_escalates_prompts_and_interrupts(self):
        self.assertIsNone(self.check(SAFE_WAITING, SAFE_SCREEN, APPROVE, text="1"))
        self.assertTrue(self.check(DONE, IDLE_AFTER_DENIAL, APPROVE, text="go", enter=True).startswith("ESCALATE"))
        self.assertTrue(self.check(SAFE_WAITING, RUNNING_TOOL, APPROVE, interrupt=True).startswith("ESCALATE"))

    def test_user_asked_lifts_the_level_but_not_the_typing_guard(self):
        self.assertIsNone(self.check(DONE, IDLE_AFTER_DENIAL, APPROVE, text="go", enter=True, user_asked=True))
        self.assertIn("input line", self.check(DONE, USER_TYPING, APPROVE, text="go", enter=True, user_asked=True))

    def test_brief_refuses_even_dialog_answers(self):
        self.assertTrue(self.check(SAFE_WAITING, SAFE_SCREEN, BRIEF, text="1").startswith("ESCALATE"))

    def test_repo_escalate_patterns_add_to_the_builtin_list(self):
        pol = {"autonomy": "full", "escalate": re.compile(r"\bmarker\b"), "repo": "x"}
        self.assertTrue(self.check(SAFE_WAITING, SAFE_SCREEN, pol, text="1").startswith("ESCALATE"))

    def test_graphite_submit_is_outbound(self):
        self.assertTrue(hq.risky("gt submit --stack"))
        self.assertTrue(hq.risky("gt ss"))
        self.assertFalse(hq.risky("gt restack"))

    def test_policy_file_merges_default_and_repo(self):
        import tempfile
        f = Path(tempfile.mkdtemp()) / "policy.toml"
        f.write_text('[default]\nautonomy = "full"\nescalate = ["npm run release"]\n'
                     '[repo.web-app]\nautonomy = "approve"\nescalate = ["git push"]\n')
        with mock.patch.object(hq, "POLICY_FILE", f):
            p = hq.policy_for("web-app")
            self.assertEqual(p["autonomy"], "approve")
            self.assertTrue(p["escalate"].search("git push origin x"))
            self.assertTrue(p["escalate"].search("npm run release"))
            self.assertEqual(hq.policy_for("mobile-app")["autonomy"], "full")

    def test_snapshot_tags_items_with_their_autonomy(self):
        data, _, _ = with_waiting_agent(PERMISSION_SCREEN)
        snap = snapshot(data, policy={"default": {"autonomy": "brief"}})
        self.assertTrue(items(snap) and all(i["autonomy"] == "brief" for i in items(snap)))


def with_task(msg, shape="scout", deliver="report", created=NOW - 600_000, ended=NOW - 60_000, **task):
    """The live fixture with one done agent turned into HQ task T1 that just ended a turn with `msg`."""
    data = copy.deepcopy(FIXTURE)
    wt = next(w for w in data["worktrees"] if w["displayName"] == "Checkout flow redesign")
    agent = next(a for a in wt["agents"] if a["state"] == "done")
    term = next(t for t in data["terminals"] if f"{t['tabId']}:{t['leafId']}" == agent["paneKey"])
    agent.update(lastAssistantMessage=msg, prompt="[from OpenHQ] Task T1: check things", interrupted=False,
                 outcome=None, stateStartedAt=ended, mainAgent={"state": "done", "stateStartedAt": ended})
    state = {"baseline_ms": 0, "tasks": {"T1": {"id": "T1", "title": "check", "shape": shape, "deliver": deliver,
                                                "status": "running", "created_ms": created, "handle": None,
                                                "worktree_id": wt["worktreeId"], **task}}}
    return data, state, wt, term


class Tasks(unittest.TestCase):
    def test_scout_with_result_and_report_is_done_and_not_double_reported(self):
        data, state, wt, term = with_task("Found it.\nHQ-RESULT: done — two flaky tests")
        data["reports"] = {"T1": 120}
        snap = snapshot(data, state=state)
        done = items(snap, "task_done")
        self.assertEqual(len(done), 1)
        self.assertIn("two flaky tests", done[0]["why"])
        self.assertFalse([i for i in items(snap, "finished_unseen") if i["handle"] == term["handle"]])
        self.assertEqual(snap["_updates"]["task_handles"], {"T1": term["handle"]})

    def test_missing_report_or_result_line_or_blocked_is_not_met(self):
        for msg, reports, needle in (("HQ-RESULT: done — ok", {}, "report"),
                                     ("Tests failed with an import error.", {"T1": 5}, "HQ-RESULT"),
                                     ("Should I also bump the version?", {"T1": 5}, "HQ-RESULT"),
                                     ("HQ-RESULT: blocked — need DB creds", {"T1": 5}, "need DB creds")):
            data, state, _, _ = with_task(msg)
            data["reports"] = reports
            unmet = items(snapshot(data, state=state), "task_unmet")
            self.assertEqual(len(unmet), 1, msg)
            self.assertIn(needle, unmet[0]["why"])
            self.assertEqual(unmet[0]["priority"], 1)

    def test_local_ship_needs_a_new_commit(self):
        data, state, wt, _ = with_task("HQ-RESULT: done — fixed", shape="ship", deliver="local", start_head="aaa")
        data["heads"] = {wt["path"]: "aaa"}
        self.assertTrue(items(snapshot(data, state=copy.deepcopy(state)), "task_unmet"))
        data["heads"] = {wt["path"]: "bbbbbbbbbbbbbbbb"}
        done = items(snapshot(data, state=state), "task_done")
        self.assertEqual(done[0]["evidence"], "commit bbbbbbbbbbbb")

    def test_closed_task_result_is_not_reported_again_as_finished(self):
        # after ack closed T2, its result turn came back as finished_unseen
        data, state, _, term = with_task("HQ-RESULT: done — x")
        state["tasks"]["T1"].update(status="done", handle=term["handle"], closed_ms=NOW)
        snap = snapshot(data, state=state)
        self.assertFalse([i for i in items(snap) if i["handle"] == term["handle"]])

    def test_turn_older_than_the_task_is_ignored(self):
        data, state, _, term = with_task("HQ-RESULT: done — x", created=NOW)
        snap = snapshot(data, state=state)
        self.assertFalse(items(snap, "task_done") + items(snap, "task_unmet"))

    def test_task_without_a_live_agent_is_reported_lost(self):
        data, state, wt, _ = with_task("x")
        state["tasks"]["T1"].update(handle="term_gone")
        for w in data["worktrees"]:
            for a in w.get("agents") or []:
                a["prompt"] = "something else"
        snap = snapshot(data, state=copy.deepcopy(state))  # first miss: a re-check, not a P1 (Orca restarts)
        self.assertFalse(items(snap, "task_unmet"))
        self.assertIn("re-checking", items(snap, "task_progress")[-1]["why"])
        self.assertEqual(snap["_updates"]["task_lost_seen"], {"T1": NOW})
        state["tasks"]["T1"]["lost_seen_ms"] = NOW - 30_000  # 30 s later: still a re-check
        self.assertFalse(items(snapshot(data, state=copy.deepcopy(state)), "task_unmet"))
        state["tasks"]["T1"]["lost_seen_ms"] = NOW - 61_000
        snap = snapshot(data, state=copy.deepcopy(state))
        unmet = items(snap, "task_unmet")
        self.assertTrue(any("no live agent" in i["why"] for i in unmet))
        self.assertEqual(snap["_updates"]["task_lost_seen"], {})
        st = {"tasks": {"T1": {"id": "T1"}}, "pr_cache": {}}
        hq.merge_updates(st, {"pr_cache": {}, "baseline_ms": 0, "task_lost_seen": {"T1": 5}})
        hq.merge_updates(st, {"pr_cache": {}, "baseline_ms": 0, "task_lost_seen": {"T1": 9}})
        self.assertEqual(st["tasks"]["T1"]["lost_seen_ms"], 5)  # the first sighting counts
        hq.merge_updates(st, {"pr_cache": {}, "baseline_ms": 0, "task_lost_seen": {"T1": None}})
        self.assertNotIn("lost_seen_ms", st["tasks"]["T1"])

    def test_a_pause_without_the_result_line_rides_along(self):
        data, state, _, _ = with_task("I think it is done", ended=NOW - 5 * 60_000)
        snap = snapshot(data, state=state)
        self.assertFalse(items(snap, "task_unmet"))
        (it,) = items(snap, "task_paused")
        self.assertEqual(it["priority"], 2)
        self.assertIsNone(hq.wake_reason([it], {"watch": {"last_wake_ms": 0}})[0])  # never wakes alone
        self.assertFalse(items(snap, "peer_silent"))
        data, state, _, _ = with_task("I think it is done", ended=NOW - 60 * 60_000, created=NOW - 120 * 60_000)
        self.assertTrue(items(snapshot(data, state=state), "peer_silent"))  # quiet past peer_min: P2 that wakes



    def test_brief_carries_the_contract_and_the_typed_pointer_is_one_short_line(self):
        t = {"id": "T4", "title": "Fix login", "task": "Fix the\nflaky test.", "done": "test passes 10x",
             "shape": "ship", "deliver": "local"}
        b = hq.task_brief(t)
        self.assertTrue(b.startswith("# [from OpenHQ] Task T4: Fix login"))
        self.assertIn("HQ-RESULT: done", b)
        self.assertIn("do not push", b)
        p = hq.task_pointer(t)
        self.assertNotIn("\n", p)
        self.assertLess(len(p) - len(hq.tilde(hq.brief_file("T4"))), 60)
        self.assertEqual(hq.TASK_PROMPT_RE.match(p).group(1), "T4")  # tasks are matched to agents by this prefix
        self.assertIn(hq.tilde(hq.brief_file("T4")), p)


GREEN = [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS", "startedAt": "2026-10-22T10:00:00Z"}]
RUNNING = [{"name": "ci", "status": "IN_PROGRESS", "conclusion": "", "startedAt": "2026-10-22T10:00:00Z"}]
RED = [{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE", "startedAt": "2026-10-22T10:00:00Z"}]


def _ref_pr(head="bbbbbbbbbbbbbbbb", checks=GREEN, state="OPEN"):
    return {"number": 4332, "state": state, "url": "https://github.com/acme/web-app/pull/4332",
            "headRefOid": head, "statusCheckRollup": checks}


class DeliverModes(unittest.TestCase):
    """45 false P1 `task_unmet` wakes, 7 of them «says done but its branch has no PR» on tasks
    that worked on an existing PR, most others waiting turns."""

    def test_existing_pr_task_with_a_new_head_is_done_without_a_worktree_pr(self):
        data, state, _, _ = with_task("Pushed the fix.\nHQ-RESULT: done — fixed #4332", shape="ship",
                                      deliver="existing-pr", pr_ref="acme/web-app#4332", start_pr_head="a" * 40)
        data["pr_refs"] = {"acme/web-app#4332": _ref_pr()}
        snap = snapshot(data, state=state)
        self.assertEqual([i["kind"] for i in items(snap) if i["kind"].startswith("task_")], ["task_done"])
        self.assertIn("4332", items(snap, "task_done")[0]["evidence"])

    def test_existing_pr_without_a_new_push_is_progress_then_unmet(self):
        for ended, kind in ((NOW - 60_000, "task_progress"), (NOW - 30 * 60_000, "task_unmet")):
            data, state, _, _ = with_task("HQ-RESULT: done — fixed", shape="ship", deliver="existing-pr",
                                          pr_ref="acme/web-app#4332", start_pr_head="b" * 40, ended=ended,
                                          created=ended - 60_000)
            data["pr_refs"] = {"acme/web-app#4332": _ref_pr(head="b" * 40)}
            got = [i for i in items(snapshot(data, state=state)) if i["kind"].startswith("task_")]
            self.assertEqual([i["kind"] for i in got], [kind])
        self.assertIn("no new push", got[0]["why"])

    def test_deliver_none_needs_only_the_result_line(self):
        data, state, _, _ = with_task("Triaged.\nHQ-RESULT: done — flaky, not ours", shape="ship", deliver="none")
        self.assertEqual(len(items(snapshot(data, state=state), "task_done")), 1)

    def test_monitor_wait_is_progress_but_a_done_report_without_the_line_stays_unmet(self):
        data, state, _, _ = with_task("Pushed, monitoring until CI completes.")
        self.assertEqual([i["kind"] for i in items(snapshot(data, state=state)) if i["kind"].startswith("task_")],
                         ["task_progress"])
        data, state, _, _ = with_task("Fixed and pushed, CI green.")
        paused = items(snapshot(data, state=state), "task_paused")  # rides along, no P1
        self.assertEqual(len(paused), 1)
        self.assertIn("without an HQ-RESULT", paused[0]["why"])

    def test_deliver_values_are_validated(self):
        for ok in ("pr", "local", "none", "existing-pr:acme/web-app#4332"):
            self.assertEqual(hq.valid_deliver(ok), ok)
        for bad in ("existing-pr:4332", "existing-pr", "push"):
            with self.assertRaises(Exception):
                hq.valid_deliver(bad)

    def test_existing_pr_brief_says_push_there_and_open_no_pr(self):
        t = {"id": "T9", "title": "fix", "task": "do", "done": "x", "shape": "ship", "deliver": "existing-pr",
             "pr_ref": "acme/web-app#4332", "repo": None}
        with mock.patch.object(hq, "load_policy", return_value={}):
            b = hq.task_brief(t)
        self.assertIn("existing PR acme/web-app#4332", b)
        self.assertIn("do not open a new PR", b)


class DoneContract(unittest.TestCase):
    """done = pushed and CI started; HQ (not the worker) waits for CI and closes the task."""

    def run_pr_task(self, checks, ended=NOW - 60_000, head="c" * 40):
        data, state, wt, _ = with_task("Pushed.\nHQ-RESULT: done — fixed the login", shape="ship", deliver="pr",
                                       ended=ended, created=ended - 60_000)
        data["pr"][wt["path"]] = {**_ref_pr(head=head, checks=checks), "number": 7}
        data["heads"] = {wt["path"]: "c" * 40}
        snap = snapshot(data, state=state)
        return [i for i in items(snap) if i["kind"].startswith("task_")], state

    def test_ci_running_is_a_quiet_digest_green_is_done_red_is_unmet(self):
        got, state = self.run_pr_task(RUNNING)
        self.assertEqual([i["kind"] for i in got], ["task_progress"])
        self.assertTrue(hq.is_digest(got[0]))  # no wake for HQ, and nothing is sent to the worker
        self.assertEqual(state["tasks"]["T1"]["result"], "HQ-RESULT: done — fixed the login")
        got, _ = self.run_pr_task(GREEN)
        self.assertEqual([i["kind"] for i in got], ["task_done"])
        self.assertIn("CI green", got[0]["why"])
        got, _ = self.run_pr_task(RED)
        self.assertEqual([(i["kind"], i["priority"]) for i in got], [("task_unmet", 1)])
        self.assertIn("CI failed", got[0]["why"])

    def test_a_push_not_yet_on_the_pr_waits_then_is_unmet(self):
        got, _ = self.run_pr_task(GREEN, head="d" * 40)
        self.assertEqual([i["kind"] for i in got], ["task_progress"])
        got, _ = self.run_pr_task(GREEN, head="d" * 40, ended=NOW - 30 * 60_000)
        self.assertEqual([i["kind"] for i in got], ["task_unmet"])

    def test_ci_closes_the_task_after_the_worker_exited(self):
        data, state, wt, _ = with_task("x", shape="ship", deliver="pr", created=NOW - 3_600_000,
                                       result="HQ-RESULT: done — fixed", result_ms=NOW - 1_800_000)
        for w in data["worktrees"]:
            for a in w.get("agents") or []:
                a["prompt"] = "something else"  # the worker's pane is gone
        data["pr"][wt["path"]] = {**_ref_pr(checks=GREEN), "number": 7}
        got = [i for i in items(snapshot(data, state=state)) if i["kind"].startswith("task_")]
        self.assertEqual([i["kind"] for i in got], ["task_done"])
        self.assertTrue(got[0]["key"].startswith("task_done:") and got[0]["key"].endswith(f"T1@{NOW - 1_800_000}"))

    def test_pr_brief_says_done_is_pushed_and_ci_started(self):
        t = {"id": "T9", "title": "fix", "task": "do", "done": "x", "shape": "ship", "deliver": "pr", "repo": None}
        with mock.patch.object(hq, "load_policy", return_value={}):
            self.assertIn("do not wait for or watch CI", hq.task_brief(t))


class LedgerAndWatch(TempState):
    def test_decision_whose_item_is_gone_stays_open_and_is_only_marked_not_current(self):
        # 310 vanished as auto-obsolete before the owner answered it; only `decision close` ends one
        state = {"decisions": {"1": {"id": 1, "key": "ci_failed:w:#1@abc", "status": "open"},
                               "2": {"id": 2, "key": None, "status": "open"}}}
        for errors in (["gh pr view in /x: rate limit"], []):
            snap = {"attention": [], "errors": errors}
            hq.annotate_decisions(state, snap)
            self.assertEqual([d["status"] for d in state["decisions"].values()], ["open", "open"])
            self.assertEqual([(d["id"], d["still_current"]) for d in snap["open_decisions"]], [(1, False), (2, True)])
        snap = {"attention": [{"key": "ci_failed:w:#1@abc"}], "errors": []}
        hq.annotate_decisions(state, snap)
        self.assertEqual(snap["attention"][0]["decision"], 1)
        self.assertTrue(snap["open_decisions"][0]["still_current"])

    def test_ack_marks_a_result_reported_and_never_closes_the_task(self):
        key = "task_done:tab:leaf:T1@123"
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"snapshots": {"9": [key]}, "last_snapshot_id": "9",
                                             "tasks": {"T1": {"id": "T1", "title": "Fix it", "status": "running",
                                                              "result": "HQ-RESULT: done — fixed"}}}))
        out = io_capture(lambda: hq.cmd_ack(SimpleNamespace(snapshot=None)))
        t = hq.load_state()["tasks"]["T1"]
        self.assertEqual(t["status"], "reported")
        self.assertNotIn("closed_ms", t)
        res = json.loads(out)["results_to_close"]
        self.assertIn("hq.py task close --id T1 --outcome done", res[0])
        rows = json.loads(io_capture(lambda: hq.cmd_task(SimpleNamespace(op="list", all=False, limit=30))))
        self.assertEqual([r["id"] for r in rows], ["T1"])  # a reported task is still listed until closed

    def test_watch_does_not_fire_twice_on_items_a_cycle_forgot_to_ack(self):
        data, _, _ = with_waiting_agent(PERMISSION_SCREEN)
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": NOW}))
        hq._clock["now"] = NOW
        env = {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}
        with mock.patch.dict(os.environ, env), mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "log_action"):
            kind, snap = hq.watch_loop(0, 0, 2, notify_user=False, src=Fixture(data), sleep=lambda s: None)
            self.assertEqual(kind, "fresh")
            self.assertTrue(items(snap, "needs_input"))
            kind, _ = hq.watch_loop(0, 0, 2, notify_user=False, src=Fixture(data), sleep=lambda s: None)
            self.assertEqual(kind, "timeout")

    def test_watch_mode_off_stops_a_parked_watcher(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"watch": {"on": False}}))
        self.assertEqual(hq.watch_loop(1, follow_conf=True, src=Fixture(FIXTURE))[0], "off")

    def test_watch_off_during_a_poll_wakes_nobody(self):
        # "watch-mode off" landed mid-poll and the watcher still woke HQ
        data, _, _ = with_waiting_agent(PERMISSION_SCREEN)
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": NOW}))
        hq._clock["now"] = NOW
        real = hq.collect

        def collect_then_off(*a, **kw):
            snap = real(*a, **kw)
            st = hq.load_state()
            st["watch"] = {"on": False}
            hq.STATE_FILE.write_text(json.dumps(st))
            return snap

        with mock.patch.dict(os.environ, {"ORCA_PANE_KEY": SELF_PANE}), \
                mock.patch.object(hq, "load_policy", return_value={}), mock.patch.object(hq, "collect", collect_then_off):
            self.assertEqual(hq.watch_loop(1, 0, 2, notify_user=False, follow_conf=True, src=Fixture(data))[0], "off")
        self.assertFalse(hq.load_state().get("woken"))

    def run_hook(self, result):
        import io
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.tmp)}), \
                mock.patch.object(hq, "HQ_HOME", self.tmp), mock.patch.object(hq, "log_action"), \
                mock.patch.object(hq.sys, "stdin", SimpleNamespace(read=lambda: "{}")), \
                mock.patch.object(hq.sys, "stderr", err), mock.patch.object(hq, "watch_loop", return_value=result):
            try:
                hq.cmd_hook_stop(SimpleNamespace(max_minutes=470))
                code = 0
            except SystemExit as e:
                code = e.code
        return code, err.getvalue()

    def test_quiet_park_heartbeats_then_stops_and_a_new_turn_rearms(self):
        self.patches.append(mock.patch.object(hq, "SCHEDULES", []))  # no schedules: the old idle stop applies
        self.patches[-1].start()
        for n in (1, 2):
            code, err = self.run_hook(("timeout", None))
            self.assertEqual(code, 2)
            self.assertIn("heartbeat", err)
            self.assertEqual(hq.watch_conf(hq.load_state())["idle_heartbeats"], n)
        self.assertEqual(self.run_hook(("timeout", None)), (0, ""))  # third quiet park: stop silently
        code, err = self.run_hook(("timeout", None))  # the user's next turn: counting starts again
        self.assertEqual((code, hq.watch_conf(hq.load_state())["idle_heartbeats"]), (2, 1))

    def test_fresh_items_wake_with_the_brief_on_stderr(self):
        data, _, _ = with_waiting_agent(PERMISSION_SCREEN)
        snap = snapshot(data)
        code, err = self.run_hook(("fresh", {**snap, "attention": items(snap, "needs_input")}))
        self.assertEqual(code, 2)
        self.assertIn("OpenHQ watch: 1 new item", err)
        self.assertIn("NEEDS INPUT", err)

    def test_sleep_never_runs_past_the_deadline(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": NOW, "watch": {"interval": 900}}))
        slept = []
        with mock.patch.object(hq, "collect", side_effect=RuntimeError("orca busy")):
            hq.watch_loop(0.05, follow_conf=True, sleep=slept.append)  # a 3-second deadline
        self.assertTrue(slept and max(slept) <= 3)

    def test_hook_only_watches_from_the_hq_home(self):
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.tmp)}), \
                mock.patch.object(hq, "HQ_HOME", Path("/nonexistent/openhq")), \
                mock.patch.object(hq.sys, "stdin", SimpleNamespace(read=lambda: "{}")), \
                mock.patch.object(hq, "watch_loop") as loop:
            hq.cmd_hook_stop(SimpleNamespace(max_minutes=1))
            loop.assert_not_called()

    def test_second_hook_copy_exits_while_one_is_parked(self):
        import fcntl
        held = open(self.tmp / "watch.lock", "w")
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.tmp)}), \
                mock.patch.object(hq, "HQ_HOME", self.tmp), \
                mock.patch.object(hq.sys, "stdin", SimpleNamespace(read=lambda: "{}")), \
                mock.patch.object(hq, "watch_loop") as loop:
            hq.cmd_hook_stop(SimpleNamespace(max_minutes=1))
            loop.assert_not_called()
        held.close()

    def hook_in_home(self, payload, handle="term_hq"):
        with hq.locked_state() as st:
            st["tasks"] = {"T7": {"id": "T7", "status": "done", "handle": "term_t7"}}
            st.pop("hq_context", None)
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.tmp), "ORCA_TERMINAL_HANDLE": handle}), \
                mock.patch.object(hq, "HQ_HOME", self.tmp), \
                mock.patch.object(hq.sys, "stdin", SimpleNamespace(read=lambda: json.dumps(payload))), \
                mock.patch.object(hq, "context_tokens", return_value=1000), \
                mock.patch.object(hq, "park") as park:
            hq.cmd_hook_stop(SimpleNamespace(max_minutes=1))
        return park.called, hq.load_state().get("hq_context")

    def test_task_sessions_in_the_hq_home_never_take_the_watcher(self):
        """A task agent started in the HQ home loads the home's Stop hook: it must not take watch.lock."""
        tr = self.tmp / "t.jsonl"
        lines = [{"type": "user", "isMeta": True, "message": {"role": "user", "content": "<hook output>"}},
                 {"type": "user", "message": {"role": "user", "content": "[from OpenHQ] Task T999: read the brief"}},
                 {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}]
        tr.write_text("".join(json.dumps(x) + "\n" for x in lines))
        payload = {"session_id": "s", "transcript_path": str(tr)}
        self.assertEqual(self.hook_in_home(payload, handle="term_t7"), (False, None))  # a done task's terminal
        self.assertEqual(self.hook_in_home(payload), (False, None))  # an HQ prompt began the session
        hq_tr = self.tmp / "hq.jsonl"
        hq_tr.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": [
            {"type": "text", "text": "/openhq"}]}}) + "\n")
        parked, ctx = self.hook_in_home({"session_id": "hq", "transcript_path": str(hq_tr)})
        self.assertTrue(parked)  # HQ's own session still parks the watcher
        self.assertEqual(ctx["transcript"], str(hq_tr))

    def test_first_user_prompt_skips_meta_and_tool_results(self):
        tr = self.tmp / "t.jsonl"
        tr.write_text("not json\n" + "".join(json.dumps(x) + "\n" for x in [
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
            {"type": "user", "message": {"content": "  hello  "}}]))
        self.assertEqual(hq.first_user_prompt(str(tr)), "hello")
        self.assertEqual(hq.first_user_prompt(str(self.tmp / "missing.jsonl")), "")
        self.assertEqual(hq.first_user_prompt(None), "")


def _pr(num, **kw):
    n = {"number": num, "title": f"pr {num}", "url": f"https://github.com/acme/app/pull/{num}", "isDraft": False,
         "headRefName": f"b{num}", "baseRefName": "hotfix", "headRefOid": f"{num:040d}", "reviewDecision": None,
         "mergeStateStatus": "CLEAN", "repository": {"nameWithOwner": "acme/app"},
         "assignees": {"nodes": []}, "reviewRequests": {"nodes": []}, "latestReviews": {"nodes": []},
         "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS", "contexts": {"nodes": []}}}}]}}
    n.update(kw)
    return n


def _thread(tid, login, resolved=False):
    """One `openThreads` node of the inbox: a review thread and its opening comment."""
    return {"id": tid, "isResolved": resolved,
            "comments": {"nodes": [{"url": f"https://github.com/acme/app/pull/1#r{tid}", "author": {"login": login}}]}}


class InboxCheckPageCut(unittest.TestCase):
    """The inbox fetches 100 check contexts; a cancelled duplicate run pushes a PR past 100 and the newer run of a
    required gate falls behind the cut (a false P1 ci_failed)."""

    @staticmethod
    def node(newest):
        old = [{"name": "backend-required", "conclusion": "FAILURE", "status": "COMPLETED",
                "startedAt": "2026-11-19T22:36:07Z"}]  # gate of the cancelled duplicate run
        old += [{"name": f"job{i}", "conclusion": "SUCCESS", "status": "COMPLETED",
                 "startedAt": "2026-11-19T22:36:10Z"} for i in range(99)]
        full = old + [{"name": "backend-required", "status": "COMPLETED", "startedAt": "2026-11-19T22:36:26Z",
                       "detailsUrl": "https://github.com/x", **newest}]
        roll = {"state": "FAILURE", "contexts": {"pageInfo": {"hasNextPage": True}, "nodes": old}}
        n = _pr(412, repository={"nameWithOwner": "acme/web"},
                commits={"nodes": [{"commit": {"statusCheckRollup": roll}}]})
        return n, json.dumps({"statusCheckRollup": full})

    def kinds(self, n):
        return [k for k, *_ in hq.inbox_items({"viewer": {"login": "me"}, "authored": {"nodes": [n]}},
                                              {"acme/web": "web"}, {}, {})]

    def complete(self, newest, rc=0):
        n, out = self.node(newest)
        with mock.patch.object(hq, "run", return_value=(rc, out if rc == 0 else "", "")) as run:
            hq.LiveSource()._complete_checks(n)
        self.assertEqual(run.call_args[0][0][:4], ["gh", "pr", "view", "412"])
        return n

    def test_cancelled_then_passed_past_the_cut_gives_no_item(self):
        n = self.complete({"conclusion": "SUCCESS"})
        self.assertEqual(self.kinds(n), [])
        nodes = n["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"]
        self.assertEqual((len(nodes), "detailsUrl" in nodes[-1]), (101, False))  # trimmed: cached in state.json

    def test_newest_failure_past_the_cut_still_fires(self):
        self.assertEqual(self.kinds(self.complete({"conclusion": "FAILURE"})), ["ci_failed"])

    def test_pending_rerun_past_the_cut_gives_no_item(self):
        self.assertEqual(self.kinds(self.complete({"conclusion": "", "status": "IN_PROGRESS"})), [])

    def test_failed_fetch_keeps_the_cut_list_noisy_not_silent(self):
        self.assertEqual(self.kinds(self.complete({"conclusion": "SUCCESS"}, rc=1)), ["ci_failed"])

    def test_the_inbox_query_asks_whether_the_contexts_were_cut(self):
        self.assertIn("contexts(first: 100) { pageInfo { hasNextPage }", hq.INBOX_QUERY)
        self.assertIn("self._complete_checks", inspect.getsource(hq.LiveSource.inbox))

    def test_uncut_list_is_not_refetched(self):
        n, _ = self.node({"conclusion": "SUCCESS"})
        n["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["pageInfo"]["hasNextPage"] = False
        with mock.patch.object(hq, "run", side_effect=AssertionError("run")):
            hq.LiveSource()._complete_checks(n)


class InboxTest(unittest.TestCase):
    SLUGS = {"acme/app": "app"}

    def setUp(self):
        p = mock.patch.object(hq, "qa_team", return_value=("acme", "qa"))
        p.start()
        self.addCleanup(p.stop)

    def data(self, authored=(), requested=(), merged=(), qa=("qa1",)):
        return {"viewer": {"login": "me"}, "qa_members": list(qa) if qa is not None else None,
                "authored": {"nodes": list(authored)}, "requested": {"nodes": list(requested)},
                "merged": {"nodes": list(merged)}}

    def kinds(self, data, wt_prs=None, merged_wts=None):
        return [(k, w["worktreeId"], turn) for k, w, _why, _ev, turn in
                hq.inbox_items(data, self.SLUGS, wt_prs or {}, merged_wts or {})]

    def test_approved_green_pr_without_qa_assignee_needs_qa(self):
        out = self.kinds(self.data([_pr(1, reviewDecision="APPROVED")]))
        self.assertEqual([k for k, *_ in out], ["pr_next_step"])
        self.assertEqual(self.kinds(self.data([_pr(1, reviewDecision="APPROVED",
                                                   assignees={"nodes": [{"login": "qa1"}]})])), [])

    def test_qa_step_is_skipped_when_the_team_is_unknown_or_checks_fail(self):
        self.assertEqual(self.kinds(self.data([_pr(1, reviewDecision="APPROVED")], qa=None)), [])
        red = {"nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE", "contexts": {"nodes": [
            {"name": "backend", "conclusion": "FAILURE"}]}}}}]}
        out = self.kinds(self.data([_pr(1, reviewDecision="APPROVED", commits=red)]))
        self.assertEqual([k for k, *_ in out], ["ci_failed"])

    def test_stacked_child_of_an_approved_parent_needs_a_reviewer(self):
        parent = _pr(1, reviewDecision="APPROVED", assignees={"nodes": [{"login": "qa1"}]})
        child = _pr(2, baseRefName="b1")
        out = self.kinds(self.data([parent, child]))
        self.assertEqual(out, [("pr_next_step", "pr:acme/app#2", f"stack:#2@{2:040d}"[:len('stack:#2@') + 12])])
        asked = _pr(2, baseRefName="b1", reviewRequests={"nodes": [{"requestedReviewer": {"login": "bob"}}]})
        self.assertEqual(self.kinds(self.data([parent, asked])), [])

    def test_worktree_prs_are_not_repeated_but_attach_next_steps(self):
        w = {"worktreeId": "wt1", "displayName": "ws", "repo": "app"}
        pr = _pr(3, reviewDecision="APPROVED", mergeStateStatus="DIRTY")
        out = self.kinds(self.data([pr]), wt_prs={("app", 3): w})
        self.assertEqual([(k, wid) for k, wid, _ in out], [("pr_next_step", "wt1")])
        out = self.kinds(self.data([pr]))
        self.assertEqual(sorted(k for k, *_ in out), ["conflicts", "pr_next_step"])

    def test_repos_orca_does_not_know_are_ignored(self):
        other = _pr(4, reviewDecision="CHANGES_REQUESTED", repository={"nameWithOwner": "someone/else"})
        self.assertEqual(self.kinds(self.data([other])), [])

    def test_review_request_key_follows_the_latest_request_and_old_ones_are_skipped(self):
        hq._clock["now"] = 1792500000000  # 2026-10-20
        def req(ts):
            return {"number": 9, "title": "t", "url": "u", "isDraft": False, "headRefOid": "a" * 40,
                    "author": {"login": "bob"}, "repository": {"nameWithOwner": "acme/app"},
                    "timelineItems": {"nodes": [{"createdAt": "2026-10-01T10:00:00Z", "requestedReviewer": {"login": "me"}},
                                                {"createdAt": ts, "requestedReviewer": {"login": "me"}},
                                                {"createdAt": ts, "requestedReviewer": {"login": "other"}}]}}
        try:
            out = self.kinds(self.data(requested=[req("2026-10-20T09:00:00Z")]))
            self.assertEqual(out, [("review_requested", "pr:acme/app#9", "#9@2026-10-20T09:00:00Z")])
            self.assertEqual(self.kinds(self.data(requested=[req("2026-05-20T09:00:00Z")])), [])
        finally:
            hq._clock["now"] = None

    def test_merged_pr_is_reported_only_while_a_worktree_is_on_its_branch(self):
        m = {"number": 5, "title": "t", "url": "u", "headRefName": "b5", "mergedAt": "x",
             "repository": {"nameWithOwner": "acme/app"}}
        w = {"worktreeId": "wt5", "displayName": "ws", "repo": "app"}
        self.assertEqual(self.kinds(self.data(merged=[m])), [])
        self.assertEqual([k for k, *_ in self.kinds(self.data(merged=[m]), merged_wts={("app", "b5"): w})], ["pr_merged"])

    def test_approved_pr_with_open_human_threads_is_a_lasting_p1_item_keyed_on_the_threads(self):
        # rev-bot approved but asked for fixes "before merge" in open threads; only a 24 h P2 fired
        threads = [_thread("T2", "rev-bot"), _thread("T1", "rev-bot"), _thread("T0", "rev-bot", resolved=True)]
        pr = _pr(1, reviewDecision="APPROVED", openThreads={"nodes": threads})
        out = hq.inbox_items(self.data([pr]), self.SLUGS, {}, {})
        self.assertEqual([k for k, *_ in out], ["open_threads"])  # no "assign QA" next step while fixes are open
        _k, w, why, ev, turn = out[0]
        self.assertEqual(hq.PRIORITY["open_threads"], 1)
        self.assertIn("open_threads", hq.LABEL)
        self.assertEqual(w["worktreeId"], "pr:acme/app#1")
        self.assertEqual(why, "PR #1: approved with 2 open review thread(s) by rev-bot — address the review")
        self.assertEqual(ev, pr["url"])
        same = _pr(1, reviewDecision="APPROVED", openThreads={"nodes": list(reversed(threads))})
        self.assertEqual(self.kinds(self.data([same]))[0][2], turn)  # sorted thread ids: order does not matter
        more = _pr(1, reviewDecision="APPROVED", openThreads={"nodes": threads + [_thread("T3", "jo")]})
        again = hq.inbox_items(self.data([more]), self.SLUGS, {}, {})
        self.assertNotEqual(again[0][4], turn)  # a new thread re-fires
        self.assertIn("3 open review thread(s) by jo, rev-bot", again[0][2])
        # a worktree on the PR does not report threads itself (gh pr view has none): the item attaches to it
        wt = {"worktreeId": "wt1", "displayName": "ws", "repo": "app"}
        self.assertEqual(self.kinds(self.data([pr]), wt_prs={("app", 1): wt}), [("open_threads", "wt1", turn)])
        pending = _pr(1, reviewDecision="REVIEW_REQUIRED", openThreads={"nodes": threads})
        self.assertIn("review pending, 2 open review thread(s)",
                      hq.inbox_items(self.data([pending]), self.SLUGS, {}, {})[0][2])

    def test_resolved_threads_raise_no_open_threads_item(self):
        pr = _pr(1, reviewDecision="APPROVED", assignees={"nodes": [{"login": "qa1"}]},
                 openThreads={"nodes": [_thread("T1", "rev-bot", resolved=True), _thread("T2", "jo", resolved=True)]})
        self.assertEqual(self.kinds(self.data([pr])), [])

    def test_bot_only_threads_raise_no_open_threads_item(self):
        bots = [_thread("B1", "github-actions"), _thread("B2", "coderabbitai"), _thread("B3", "claude"),
                _thread("B4", "dependabot[bot]"), _thread("B5", "renovate[bot]")]
        pr = _pr(1, reviewDecision="APPROVED", assignees={"nodes": [{"login": "qa1"}]}, openThreads={"nodes": bots})
        self.assertEqual(self.kinds(self.data([pr])), [])

    def test_owner_own_threads_raise_no_open_threads_item(self):
        own = [_thread("M1", "me"), _thread("M2", "Me")]  # the viewer's own notes, any case
        pr = _pr(1, reviewDecision="APPROVED", assignees={"nodes": [{"login": "qa1"}]}, openThreads={"nodes": own})
        self.assertEqual(self.kinds(self.data([pr])), [])

    def test_changes_requested_keeps_its_own_item_and_open_threads_stay_silent(self):
        pr = _pr(1, reviewDecision="CHANGES_REQUESTED", openThreads={"nodes": [_thread("T1", "rev-bot")]})
        self.assertEqual([k for k, *_ in self.kinds(self.data([pr]))], ["changes_requested"])

    def test_inbox_errors_are_reported_and_the_cache_is_used(self):
        data = copy.deepcopy(FIXTURE)
        data["inbox"] = {"error": "HTTP 502"}
        snap = snapshot(data, state={"inbox_cache": {"ts": 0, "data": self.data()}})
        self.assertTrue(any("PR inbox: HTTP 502; using the cached inbox" in e for e in snap["errors"]))
        snap = snapshot(data)
        self.assertTrue(any("PR inbox: HTTP 502" in e for e in snap["errors"]))

    def test_inbox_is_cached_and_no_inbox_skips_it(self):
        data = copy.deepcopy(FIXTURE)
        data["inbox"] = self.data()
        state = {}
        snapshot(data, state=state)
        self.assertIn("inbox_cache", state)
        with mock.patch.object(Fixture, "inbox", side_effect=AssertionError("fetched again")):
            snapshot(data, state=state)                       # fresh cache: no fetch
            snapshot(data, state=state, with_inbox=False)     # --no-inbox: no fetch


class CheckOutcomes(unittest.TestCase):
    def test_a_rerun_supersedes_the_cancelled_run_of_the_same_check(self):
        checks = [{"name": "backend", "conclusion": "CANCELLED", "startedAt": "2026-10-19T15:00:00Z"},
                  {"name": "backend", "conclusion": "SUCCESS", "startedAt": "2026-10-19T16:00:00Z"},
                  {"name": "lint", "conclusion": "FAILURE", "startedAt": "2026-10-19T16:00:00Z"}]
        self.assertEqual(hq.check_outcomes(checks), (["lint"], []))

    def test_a_cancelled_latest_run_is_counted_apart_not_as_failed(self):
        pr = {"number": 1, "statusCheckRollup": [
            {"name": "audit", "conclusion": "CANCELLED", "startedAt": "2026-10-19T15:00:00Z"},
            {"name": "audit", "conclusion": "", "status": "IN_PROGRESS", "startedAt": "2026-10-20T09:00:00Z",
             "completedAt": "0001-01-01T00:00:00Z"},
            {"name": "plan", "conclusion": "CANCELLED", "startedAt": "2026-10-19T15:00:00Z"}]}
        s = hq.summarize_pr(pr)
        self.assertEqual((s["checks_failed"], s["checks_cancelled"], s["checks_pending"]), ([], 1, 1))


class FollowupTest(TempState):
    def _fu(self, n, due, **kw):
        return {"id": n, "due": due, "text": f"thing {n}", "key": None, "repo": None, "status": "open", **kw}

    def test_due_followup_is_an_item_with_a_stable_key_until_snoozed(self):
        hq._clock["now"] = NOW
        today, later = hq.local_date(), hq.local_date(3)
        state = {"followups": {"1": self._fu(1, today), "2": self._fu(2, later), "3": self._fu(3, today, status="done")}}
        snap = snapshot(state=state)
        got = items(snap, "followup_due")
        self.assertEqual([(i["worktree_id"], i["priority"], i["new"]) for i in got], [("followup:1", 2, True)])
        self.assertEqual([f["id"] for f in snap["followups_soon"]], [1, 2])
        state["acked"][got[0]["key"]] = NOW
        self.assertFalse(items(snapshot(state=state), "followup_due")[0]["new"])  # acked: no re-fire
        state["followups"]["1"]["snooze_until"] = later
        self.assertEqual(items(snapshot(state=state), "followup_due"), [])
        later_data = {**FIXTURE, "now_ms": NOW + 3 * 86_400_000}
        again = items(snapshot(later_data, state=state), "followup_due")
        self.assertEqual([(i["worktree_id"], i["new"]) for i in again], [("followup:1", True), ("followup:2", True)])
        hq._clock["now"] = None

    def test_cli_add_reuses_the_key_and_recall_lists_it(self):
        base = dict(id=None, due=None, until=None, text=None, key=None, repo=None, note=None, all=False)
        out = io_capture(lambda: hq.cmd_followup(SimpleNamespace(**{**base, "op": "add", "due": "2026-10-21",
                                                                     "text": "ping  Pat", "key": "k1"})))
        self.assertEqual(json.loads(out), {"id": 1})
        hq._clock["now"] = NOW
        out = io_capture(lambda: hq.cmd_followup(SimpleNamespace(**{**base, "op": "add", "due": hq.local_date(),
                                                                     "text": "ping Pat again", "key": "k1"})))
        self.assertEqual(json.loads(out), {"id": 1, "reused": True})
        with hq.locked_state() as st:
            st["decisions"] = {"5": {"id": 5, "status": "open", "summary": "pick a milestone", "proposal": "set 26.1"}}
        rec = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=5, no_deja=True)))
        self.assertIn("5 · decide · pick a milestone", rec)
        self.assertIn("F1", rec)  # re-added with today's date: due
        self.assertIn("DUE", rec)
        io_capture(lambda: hq.cmd_followup(SimpleNamespace(**{**base, "op": "close", "id": 1})))
        self.assertIn("## Follow-ups (open 0", io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=5, no_deja=True))))
        hq._clock["now"] = None
        with self.assertRaises(SystemExit):
            hq.cmd_followup(SimpleNamespace(**{**base, "op": "add", "due": "21.10.2026", "text": "x"}))


class HoldTest(TempState):
    """A hold outlives the decision that made it and blocks proposals against it."""

    def hold(self, **kw):
        base = dict(op="set", ref=["#4398", "1000000000000001"], reason="paused by Sam: keep draft",
                    source="decision 68", lift="form direction settled", repo="web-app", id=None, note=None, all=False)
        return io_capture(lambda: hq.cmd_hold(SimpleNamespace(**{**base, **kw})))

    def open_decision(self, body, lift=None):
        with mock.patch("sys.stdin", __import__("io").StringIO(json.dumps(body))):
            return io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="open", id=None, outcome=None, note=None,
                                                                       lift_hold=lift)))

    def supersede(self, **kw):
        base = dict(op="supersede", id=1, outcome=None, note="the service releases 0.2.3 from main since 06.11", by=None)
        return io_capture(lambda: hq.cmd_decision(SimpleNamespace(**{**base, **kw})))

    def test_decision_supersede_marks_state_timeline_recall_and_dossier(self):
        """A decision that pinned a version stayed a fact after the service moved on."""
        hq._clock["now"] = NOW
        self.open_decision([{"summary": "cdn prod pinned to 0.1.6 in the compose file", "proposal": "keep the cdn pin",
                             "repo": "cdn"}])
        io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="close", id=1, outcome="done", note=None,
                                                           owner_quote="go 1")))
        self.open_decision([{"summary": "cdn release model: tag from main", "proposal": "release cdn from main"}])
        for kw in ({"note": " "}, {"by": "1"}, {"by": "D99"}, {"by": "n-nope"}, {"id": 42}):
            with self.assertRaises(SystemExit):
                self.supersede(**kw)
        self.assertNotIn("superseded", hq.load_state()["decisions"]["1"])  # refusals write nothing
        out = json.loads(self.supersede(by="d2"))
        self.assertEqual((out["status"], out["superseded"]["by"]), ("done", "D2"))
        st = hq.load_state()
        rows = [e for e in hq.read_timeline(30) if e.get("supersedes_decision") == 1]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["kind"], rows[0]["id"]), ("note", st["decisions"]["1"]["superseded"]["note_id"]))
        self.assertIn("is superseded by D2: the service releases 0.2.3", rows[0]["text"])
        dos = "\n".join(hq.dossier_lines(st, "cdn"))
        self.assertRegex(dos, r"D1 \[done\].*SUPERSEDED \d\d\.\d\d by D2: the service releases 0\.2\.3")
        with self.assertRaises(SystemExit) as cm:
            self.supersede()
        self.assertIn("already superseded", str(cm.exception.code))
        rec = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=10, no_deja=True)))
        self.assertRegex(rec, r"Decision 1 \(.*\) is superseded by D2")
        self.assertNotIn("CORRECTION: Decision 1", rec)  # HQ's fix, not the owner's words
        with self.assertRaises(SystemExit) as cm:  # an open owner ask closes only through `decision close`
            self.supersede(id=2, note="never needed", by=rows[0]["id"])
        self.assertIn("is open: close it first", str(cm.exception.code))
        self.assertEqual([r["id"] for r in hq.asks_rows(hq.load_state())], [2])
        io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="close", id=2, outcome="obsolete", note="moot",
                                                           owner_quote=None)))
        out = json.loads(self.supersede(id=2, note="never needed", by=rows[0]["id"]))  # a timeline note id as --by
        self.assertEqual((out["status"], out["superseded"]["by"]), ("obsolete", rows[0]["id"]))

    def test_refs_are_found_in_free_text(self):
        self.assertEqual(hq.hold_refs("gh pr ready 4398; #4398 and pr:acme/web-app#4356, task 1000000000000001"),
                         {"#4398", "#4356", "1000000000000001"})
        self.assertEqual(hq.norm_ref("pr:acme/web-app#4398"), "#4398")
        self.assertEqual(hq.norm_ref("tracker:1000000000000001"), "1000000000000001")

    def test_decision_on_a_held_pr_is_refused_until_the_proposal_lifts_it(self):
        hq._clock["now"] = NOW
        self.hold()
        body = [{"summary": "#4398 is a draft though its parent is approved", "proposal": "gh pr ready 4398"}]
        with self.assertRaises(SystemExit) as cm:
            self.open_decision(body)
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(hq.load_state().get("decisions") or {}, {})  # nothing written
        out = json.loads(self.open_decision([{**body[0], "proposal": "ask the owner to lift H1, then gh pr ready 4398"}],
                                            lift=["H1"]))
        self.assertEqual(out[0]["id"], 1)
        self.assertTrue(any("HOLD H1" in c for c in out[0]["context"]))  # what was settled comes back with it
        other = self.open_decision([{"summary": "#4408 waits on Pat", "proposal": "ping"}])
        self.assertEqual([{"id": o["id"]} for o in json.loads(other)], [{"id": 2}])  # + the urgency fields
        self.assertEqual(json.loads(other)[0]["urgency"], "blocks")

    def test_hold_survives_closing_and_shows_in_recall_and_snapshot_items(self):
        hq._clock["now"] = NOW
        self.hold()
        self.open_decision([{"summary": "Sam asks to pause #4398", "proposal": "draft it"}], lift=["1"])
        err = __import__("io").StringIO()
        with mock.patch("sys.stderr", err):
            io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="close", id=1, outcome="done", note=None,
                                                                   owner_quote="go 1")))
        self.assertEqual(err.getvalue(), "")  # the ref is held: no reminder
        rec = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True)))
        self.assertIn("## Holds (1;", rec)
        self.assertIn("H1 #4398, 1000000000000001: paused by Sam: keep draft", rec)
        snap = {"attention": [{"key": "ci_failed:pr:acme/web-app#4398", "why": "CI failed", "workspace": "x"},
                              {"key": "ci_failed:pr:acme/web-app#4408", "why": "CI failed", "workspace": "y"}]}
        hq.annotate_holds(hq.load_state(), snap)
        self.assertIn("H1", snap["attention"][0]["hold"])
        self.assertNotIn("hold", snap["attention"][1])
        io_capture(lambda: hq.cmd_hold(SimpleNamespace(op="clear", id=1, note="direction settled", ref=None, all=False)))
        self.assertIn("## Holds (0;", io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True))))

    def test_closing_a_followup_names_refs_without_a_hold(self):
        hq._clock["now"] = NOW
        base = dict(id=None, due="2026-10-21", text="#4398 stays draft and paused", key=None, repo=None,
                    after=None, unless=None, until=None, note=None, all=False, gate="owner-date",
                    evidence="the user set the 21.10 check")
        io_capture(lambda: hq.cmd_followup(SimpleNamespace(**{**base, "op": "add"})))
        err = __import__("io").StringIO()
        with mock.patch("sys.stderr", err):
            io_capture(lambda: hq.cmd_followup(SimpleNamespace(**{**base, "op": "close", "id": 1})))
        self.assertIn("no hold on #4398", err.getvalue())


RUNBOOK_MD = """# Runbooks
## teleport
owner: tl
where: plain terminal
stale: tsh login, tsh proxy app
source: ~/.config/zsh/teleport.zsh
since: 2026-10-20

Logs in and starts the proxies.

## mailcli-login
owner: mailcli auth login --scopes https://x/gmail.modify
where: plain terminal
stale: mailcli auth login
since: 2026-10-23
"""


class MemoryDisciplineTest(TempState):
    """Runbook relay, dossier, past events and corrections."""

    def setUp(self):
        super().setUp()
        (self.tmp / "runbooks.md").write_text(RUNBOOK_MD)
        (self.tmp / "memory").mkdir()
        hq._clock["now"] = NOW

    def tearDown(self):
        hq._clock["now"] = None
        super().tearDown()

    def test_relay_accepts_the_runbook_command_and_refuses_the_old_way(self):
        books = hq.runbooks_load()
        self.assertEqual(books["teleport"]["stale_list"], ["tsh login", "tsh proxy app"])
        self.assertEqual(hq.relay_check("! tsh login --proxy=teleport.acme.example:443", books)[0], 2)
        self.assertEqual(hq.relay_check("tl", books)[0], 0)
        self.assertEqual(hq.relay_check("please settle the bill", books)[0], 1)  # `tl` only as a whole token
        self.assertEqual(hq.relay_check("mailcli auth login --scopes https://x/gmail.modify", books)[0], 0)
        self.assertEqual(hq.relay_check("mailcli auth login", books)[0], 2)

    def test_a_lone_dash_in_stale_means_none(self):
        (self.tmp / "runbooks.md").write_text(RUNBOOK_MD + "\n## bundles\nowner: wip-bundle\nstale: -\n"
                                              "\n## notes\nowner: notes-sync\nstale: none\n")
        books = hq.runbooks_load()
        self.assertEqual(books["bundles"]["stale_list"], [])
        self.assertEqual(books["notes"]["stale_list"], [])
        self.assertEqual(hq.relay_check("run make-build -j4", books)[0], 1)  # a hyphen is not a stale command
        self.assertEqual(hq.stale_in_answer("Done: re-ran the follow-up check", books), [])

    def test_hook_stop_wakes_once_when_the_answer_names_an_old_way(self):
        books = hq.runbooks_load()
        keys = lambda t: [e["key"] for e in hq.stale_in_answer(t, books)]  # noqa: E731
        self.assertEqual(keys("Sign in: `! tsh login --proxy=x` and `mailcli auth login --scopes https://x/gmail.modify`"),
                         ["teleport"])  # another runbook's command next to it does not excuse it
        self.assertEqual(keys("Ignore `tsh login`, use `tl` in a regular terminal"), [])
        payload = json.dumps({"last_assistant_message": "Run `! tsh login`", "cwd": str(hq.HQ_HOME)})
        def stop():
            with mock.patch.object(hq.sys, "stdin", mock.Mock(read=lambda: payload)), \
                    mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(hq.HQ_HOME)}), \
                    mock.patch.object(hq, "watch_conf", return_value={"on": False}):
                hq.cmd_hook_stop(SimpleNamespace(max_minutes=1))
        with self.assertRaises(SystemExit) as cm, mock.patch.object(hq.sys, "stderr", io.StringIO()) as err:
            stop()
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("runbook teleport", err.getvalue())
        stop()  # the same answer is checked once

    def test_dossier_gathers_holds_decisions_followups_notes_memory_and_runbook(self):
        st = hq.load_state()
        with hq.locked_state() as state:
            state["holds"] = {"1": {"id": 1, "refs": ["#4398"], "reason": "paused", "status": "open", "created_ms": NOW}}
            state["decisions"] = {"68": {"id": 68, "summary": "Sam asks to pause #4398", "proposal": "draft it",
                                         "status": "done", "opened_ms": NOW}}
            state["followups"] = {"4": {"id": 4, "due": "2026-10-23", "text": "#4398 stays draft", "status": "done",
                                        "note": "superseded"}}
        io_capture(lambda: hq.cmd_note(SimpleNamespace(text="#4398 paused on Sam's request", repo=None, at=None)))
        (self.tmp / "memory" / "x.md").write_text("---\ndescription: about #4398\n---\nbody")
        lines = hq.dossier_lines(hq.load_state(), "#4398")
        text = "\n".join(lines)
        for want in ("HOLD H1", "D68 [done]", "F4 [done]", "paused on Sam's request", "x.md: about #4398"):
            self.assertIn(want, text)
        tl = "\n".join(hq.dossier_lines(hq.load_state(), "teleport"))
        self.assertIn("runbook teleport: tl", tl)
        self.assertIsNotNone(st)

    def test_past_event_needs_its_time_and_source_and_recall_shows_it(self):
        base = dict(text="tl helper created", repo=None, at=None, event=True, source=None)
        with self.assertRaises(SystemExit):
            hq.cmd_note(SimpleNamespace(**base))
        io_capture(lambda: hq.cmd_note(SimpleNamespace(**{**base, "at": "2026-10-20 12:27",
                                                          "source": "teleport.zsh birth time"})))
        rec = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True)))
        self.assertIn("happened Tue 20.10 12:27 (source: teleport.zsh birth time): tl helper created", rec)
        err = __import__("io").StringIO()
        with mock.patch("sys.stderr", err):
            io_capture(lambda: hq.cmd_note(SimpleNamespace(text="we built it on 20.10", repo=None, at=None)))
        self.assertIn("A past event?", err.getvalue())

    def test_memory_lint_flags_stale_commands_unverified_and_related_memories(self):
        mem = self.tmp / "memory"
        (mem / "old.md").write_text("---\nname: old\nverified: 2026-10-20\n---\nUse `tl` for Teleport, see #4398.")
        new = mem / "new.md"
        new.write_text("---\nname: new\n---\nAsk the owner to run `! tsh login --proxy=teleport.acme.example:443`. #4398")
        out = "\n".join(hq.memory_lint(new))
        self.assertIn("no `verified:`", out)
        self.assertIn("runbook teleport says `tl`", out)
        self.assertIn("also about #4398: ", out)
        self.assertNotIn("no `verified:`", "\n".join(hq.memory_lint(mem / "old.md")))

    def test_guard_hook_reminds_on_helper_writes_and_stays_silent_elsewhere(self):
        import subprocess
        hook = next((h for h in (_KIT / "hooks" / "hq-memory-guard.sh",  # the kit checkout, else the installed copy
                                 Path.home() / ".claude" / "hooks" / "hq-memory-guard.sh") if h.exists()), None)
        if not hook or not __import__("shutil").which("jq"):
            self.skipTest("hook or jq not available")
        run = lambda path: subprocess.run([str(hook)], input=json.dumps({"tool_input": {"file_path": path}}),  # noqa: E731
                                          capture_output=True, text=True, timeout=10)
        r = run(str(Path.home() / ".local" / "bin" / "my-helper"))
        self.assertEqual(r.returncode, 0)
        self.assertIn("runbooks.md", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])
        r = run("/tmp/elsewhere.txt")
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_decision_proposing_an_old_command_is_refused(self):
        body = [{"summary": "T44 needs Teleport", "proposal": "Owner runs `! tsh login --proxy=teleport.acme.example:443`"}]
        with mock.patch("sys.stdin", __import__("io").StringIO(json.dumps(body))):
            with self.assertRaises(SystemExit) as cm:
                io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="open", id=None, outcome=None, note=None)))
        self.assertEqual(cm.exception.code, 2)
        ok = [{"summary": "T44 needs Teleport", "proposal": "Owner runs `tl` in a plain terminal"}]
        with mock.patch("sys.stdin", __import__("io").StringIO(json.dumps(ok))):
            out = io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="open", id=None, outcome=None, note=None)))
        self.assertEqual(json.loads(out)[0]["id"], 1)

    def test_recall_lists_recent_memories_without_verified(self):
        (self.tmp / "memory" / "fresh.md").write_text("---\nname: fresh\n---\nx")
        (self.tmp / "memory" / "ok.md").write_text("---\nname: ok\nverified: 2026-10-23\n---\nx")
        with mock.patch.object(hq.time, "time", return_value=__import__("time").time()):
            rec = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True)))
        self.assertIn("fresh.md", rec)
        self.assertNotIn("ok.md (", rec)

    def test_note_date_reminder_ignores_version_numbers(self):
        self.assertIsNone(hq.NOTE_DATE_RE.search("worker release 0.1.37 is live"))
        self.assertIsNotNone(hq.NOTE_DATE_RE.search("we built it on 20.10"))

    def test_corrections_are_counted_in_rule_changes(self):
        io_capture(lambda: hq.cmd_note(SimpleNamespace(text="relayed stale tsh login", repo=None, at=None,
                                                       correction=True, about=None)))
        out = io_capture(lambda: hq.cmd_rule_changes(SimpleNamespace(since="7d", open=False, json=False)))
        self.assertIn("1 owner correction(s)", out)
        self.assertIn("relayed stale tsh login", out)


class TimelineTest(TempState):
    def test_events_are_journaled_and_recall_groups_them_by_day(self):
        hq._clock["now"] = NOW
        hq.timeline("milestone rule set", "web-app", "note", ts_ms=NOW - 26 * 3_600_000)
        io_capture(lambda: hq.cmd_note(SimpleNamespace(text="ProxyCo  without geo: not needed", repo="worker-svc",
                                                       at=None)))
        with mock.patch("sys.stdin", __import__("io").StringIO('[{"summary": "pick it", "proposal": "do it"}]')):
            io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="open", id=None, outcome=None, note=None)))
        io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="close", id=1, outcome="done", note="go 1",
                                                           owner_quote="go 1")))
        rows = hq.read_timeline(3)
        self.assertEqual([r["kind"] for r in rows], ["note", "note", "decision", "decision"])
        self.assertTrue(rows[1]["ts"].endswith(tuple("0123456789")) and "T" in rows[1]["ts"])  # absolute, with offset
        self.assertEqual(rows[3]["text"], "decision 1 done: pick it (go 1)")
        rec = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True)))
        days = [l for l in rec.splitlines() if l.startswith("### ")]
        self.assertEqual(len(days), 2)
        self.assertIn("(26 h ago) [web-app] milestone rule set", rec)
        self.assertIn("(0 min ago) [worker-svc] ProxyCo without geo: not needed", rec)
        self.assertEqual(hq.read_timeline(1)[0]["text"], "ProxyCo without geo: not needed")  # older one cut off
        hq._clock["now"] = None

    def test_deja_recap_keeps_hq_main_sessions_and_skips_when_slow(self):
        out = json.dumps({"sessions": [
            {"id": "f07340c1-aaaa", "project": "dev/openhq", "when": "2026-10-20T15:00:00Z",
             "lines": ["Enabled idle compaction at 700k."]},
            {"id": "a3079bed813ec7ab4", "project": "dev/openhq", "when": "2026-10-20T15:30:00Z",
             "lines": ["fork chatter"]},
            {"id": "b1-x", "project": "web-app/ondine", "when": "2026-10-20T15:10:00Z", "lines": ["other"]}]})
        with mock.patch.object(hq, "run", return_value=(0, "deja: re-reading\n" + out, "")):
            self.assertEqual(hq.deja_recap(), ["- 10-20 15:00Z Enabled idle compaction at 700k."])
        with mock.patch.object(hq, "run", return_value=(124, "", "timeout after 5s: deja recap")):
            self.assertEqual(hq.deja_recap(), ["- deja skipped: timeout after 5s: deja recap"])

    def test_integrations_policy_switches_detected_tools_off(self):
        import tempfile
        f = Path(tempfile.mkdtemp()) / "policy.toml"
        on_path = mock.patch.object(hq.shutil, "which", lambda c: f"/bin/{c}" if c in ("deja", "hs") else None)
        with on_path, mock.patch.object(hq, "POLICY_FILE", f):
            f.write_text('[default]\nautonomy = "approve"\n')  # no [integrations]: detect only, as before
            self.assertTrue(hq.integration_on("deja") and hq.integration_on("hindsight"))
            self.assertIn("`hs find", hq.recall_tools_line())
            f.write_text('[default]\nautonomy = "approve"\n[integrations]\ndeja = true\nhindsight = false\n')
            self.assertEqual((hq.integration_on("deja"), hq.integration_on("hindsight")), (True, False))
            self.assertNotIn("hs find", hq.recall_tools_line())
            self.assertIn('`deja "<keywords>"`', hq.recall_tools_line())
            self.assertEqual(hq.policy_problems({"integrations": {"deja": "yes", "firecrawl": "no", "browser_qa": True}}),
                             ["[integrations] deja = 'yes': write true or false without quotes",
                              "[integrations] firecrawl = 'no': write true or false without quotes"])
        with mock.patch.object(hq.shutil, "which", lambda c: None), mock.patch.object(hq, "POLICY_FILE", f):
            f.write_text('[integrations]\ndeja = true\n')  # on in policy, not installed: still off
            self.assertFalse(hq.integration_on("deja"))
            self.assertEqual(hq.recall_tools_line(), "")


class FinishedWhy(unittest.TestCase):
    def test_finished_why_comes_from_the_last_message_not_the_stale_title(self):
        got = items(snapshot(), "finished_unseen")
        self.assertTrue(got)
        for it in got:
            first = next((l.strip(" #*>-•⏺") for l in str(it["evidence"] or "").splitlines() if l.strip(" #*>-•⏺")), "")
            if first:
                self.assertEqual(it["why"], f"finished: {hq.clip(first, 100)}")
        hq._clock["now"] = None


class CleanupTest(unittest.TestCase):
    ROOT = hq.WORKSPACES_ROOT

    def test_cleanup_never_runs_a_file_from_the_worktree(self):
        """Review 2 N1: a checked-out PR branch could ship any script; HQ's own process never executes it."""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            dev = Path(d) / ".devcontainer" / "bin" / "dev"
            dev.parent.mkdir(parents=True)
            dev.write_text("#!/bin/sh\ntouch pwned\n")
            calls = []

            def fake_run(cmd, timeout=30, cwd=None):
                calls.append(cmd)
                if cmd[:2] == ["git", "-C"] and "--ignored=matching" in cmd:
                    return 0, "!! node_modules/\n!! .env\n!! notes/scratch.md\n", ""
                return 0, "", ""
            with mock.patch.object(hq, "run", side_effect=fake_run), mock.patch.object(hq, "_gh_prs", return_value=[]):
                f = hq.live_cleanup_facts(d, "b", None)
        self.assertFalse([c for c in calls if str(c[0]).startswith(d)], calls)
        self.assertEqual(f["ignored_kept"], [".env", "notes/scratch.md"])  # node_modules is build output
        self.assertIn(".env", hq.ignored_blocker(f["ignored_kept"]))

    def setUp(self):
        hq._clock["now"] = NOW

    def tearDown(self):
        hq._clock["now"] = None

    def wt(self, name, **kw):
        path = kw.pop("path", str(self.ROOT / "web-app" / name))
        return {"worktreeId": f"r::{path}", "displayName": name, "repo": kw.pop("repo", "web-app"), "path": path,
                "branch": f"refs/heads/{kw.pop('branch', 'api/' + name)}", "agents": kw.pop("agents", []),
                "lastActivityAt": kw.pop("last", NOW - 5 * 3_600_000), "lastOutputAt": NOW - 60_000,
                "isMainWorktree": False, "isPinned": False, **kw}

    def facts(self, **kw):
        merged = hq.time.strftime("%Y-%m-%dT%H:%M:%SZ", hq.time.gmtime((NOW - 6 * 3_600_000) / 1000))
        base = {"dirty": 0, "head": "abc", "unpushed": 0, "stash": [], "children_open": [], "gt_children": [],
                "prs": [{"number": 7, "state": "MERGED", "mergedAt": merged, "url": "u7", "headRefOid": "abc",
                         "author": {"login": "me"}}]}
        return {**base, **kw}

    def assess(self, w, facts=None, state=None, policy=None, terms=()):
        return hq.cleanup_assess(w, self.facts() if facts is None else facts, list(terms), state or {},
                                 policy or {}, "me")

    def test_merged_and_clean_is_removable(self):
        c = self.assess(self.wt("done-one"))
        self.assertEqual((c["tier"], c["blockers"], c["removable"]), ("merged_clean", [], True))

    def test_stack_parent_with_open_child_is_blocked(self):
        c = self.assess(self.wt("parent"), self.facts(children_open=[{"number": 8}],
                                                     gt_children=[{"branch": "api/kid", "prs": []}]))
        self.assertFalse(c["removable"])
        self.assertTrue(any("#8" in b for b in c["blockers"]))
        self.assertTrue(any("api/kid has no PR" in b for b in c["blockers"]))

    def test_dirty_unpushed_and_fresh_merge_block(self):
        fresh = hq.time.strftime("%Y-%m-%dT%H:%M:%SZ", hq.time.gmtime((NOW - 30 * 60_000) / 1000))
        c = self.assess(self.wt("dirty"), self.facts(dirty=3, unpushed=2, head="local",
                                                    prs=[{"number": 9, "state": "MERGED", "mergedAt": fresh,
                                                          "headRefOid": "other", "author": {"login": "me"}}]))
        self.assertEqual(len(c["blockers"]), 3)  # 3 files, 2 commits on no remote, grace period

    def test_main_checkout_and_outside_root_are_never_candidates(self):
        main = self.assess(self.wt("web-app", path=str(Path("~/code/web-app").expanduser())))
        self.assertTrue(any("never removed" in b for b in main["blockers"]))
        self.assertTrue(any("outside" in b for b in main["blockers"]))
        flagged = self.assess(self.wt("x", isMainWorktree=True))
        self.assertFalse(flagged["removable"])

    def test_keep_list_and_pin_block(self):
        pol = {"repo": {"web-app": {"cleanup_keep": ["maple"]}}}
        self.assertFalse(self.assess(self.wt("maple"), policy=pol)["removable"])
        self.assertFalse(self.assess(self.wt("pinned", isPinned=True))["removable"])

    def test_working_agent_recent_output_and_open_task_block(self):
        busy = self.wt("busy", agents=[{"state": "working"}])
        self.assertFalse(self.assess(busy)["removable"])
        recent = self.wt("recent", last=NOW - 10 * 60_000)
        self.assertTrue(any("min ago" in b for b in self.assess(recent)["blockers"]))
        # a status line re-rendering (lastOutputAt) is not activity: the default wt() prints every minute
        self.assertTrue(self.assess(self.wt("statusline"))["removable"])
        w = self.wt("tasked")
        st = {"tasks": {"T9": {"status": "running", "worktree_id": w["worktreeId"]}}}
        self.assertTrue(any("T9" in b for b in self.assess(w, state=st)["blockers"]))

    def test_idle_long_needs_include_idle_and_throwaway_force(self):
        idle = self.assess(self.wt("old", last=NOW - 5 * 86_400_000), self.facts(prs=[]))
        self.assertEqual((idle["tier"], idle["removable"]), ("idle_long", True))
        args = SimpleNamespace(include_idle=False, force_throwaway=False)
        self.assertIn("--include-idle", hq.cleanup_apply_one(idle, args)["refused"])
        hq_w = self.wt("hq-test", repo="openhq", path=str(self.ROOT / "openhq" / "hq-test"))
        thr = self.assess(hq_w, self.facts(prs=[], dirty=2))
        self.assertEqual(thr["tier"], "hq_throwaway")
        self.assertIn("uncommitted", hq.cleanup_apply_one(thr, args)["refused"])
        with mock.patch.object(hq, "DRY_RUN", True):
            r = hq.cleanup_apply_one(thr, SimpleNamespace(include_idle=False, force_throwaway=True))
        self.assertTrue(r["dry_run"])
        self.assertTrue(r["would_run"][-1].endswith("--force --json"))

    def test_openhq_agent_workspace_on_local_base_is_throwaway(self):
        # agents started on openhq edit ~/.claude; their worktree has no remote and no commit of its own
        w = self.wt("audit-eval", repo="openhq", path=str(self.ROOT / "openhq" / "audit-eval"))
        nores = {"error": "no git remotes found"}
        on_base = self.assess(w, self.facts(prs=nores, children_open=nores, unpushed=1, in_local_base=True))
        self.assertEqual((on_base["tier"], on_base["removable"]), ("hq_throwaway", True))
        own = self.assess(w, self.facts(prs=nores, children_open=nores, unpushed=2, in_local_base=False))
        self.assertFalse(own["removable"])

    def test_review_worktree_and_hold(self):
        rv = self.wt("review-4410", facts=None)
        f = self.facts(prs=[{"number": 4410, "state": "OPEN", "author": {"login": "rev-bot"}}], my_review=True)
        c = self.assess(rv, f)
        self.assertEqual((c["tier"], c["removable"]), ("review_done", True))
        st = {"cleanup_hold": {rv["path"]: NOW + 3_600_000}}
        self.assertTrue(any("on hold" in b for b in self.assess(rv, f, state=st)["blockers"]))

    def test_snapshot_hint_groups_finished_workspaces_per_repo(self):
        w1, w2 = self.wt("a"), self.wt("b")
        rows = [{"worktree_id": w["worktreeId"], "workspace": w["displayName"], "repo": "web-app", "path": w["path"],
                 "branch": "x", "agents": [{"state": "done"}], "idle_min": 300, "git": {"dirty": d, "ahead": 0},
                 "pr": {"state": "MERGED"}} for w, d in ((w1, 0), (w2, 1))]
        self.assertEqual(hq.cleanup_snapshot_items(rows, [w1, w2], {}, {}), [("web-app", ["a"])])


def _it(kind, prio=None, key=None, evidence=None, new=True):
    return {"kind": kind, "priority": prio or hq.PRIORITY[kind], "key": key or f"{kind}:x", "new": new,
            "evidence": evidence, "workspace": "ws", "repo": "r", "worktree_id": f"w-{kind}", "why": f"finished: {kind}"}


class QuietFollowups(unittest.TestCase):
    """quiet hours swallowed the 9:30 follow-ups booked after the owner's GO."""

    def test_timed_or_decision_followups_pierce_quiet_hours(self):
        hq._clock["now"] = NOW
        state = {"watch": {"quiet": "00:00-23:59", "last_wake_ms": 0}}
        plain = _it("followup_due")
        self.assertIsNone(hq.wake_reason([plain], state)[0])
        self.assertEqual(hq.wake_reason([{**plain, "pierces_quiet": True}], state)[0], "timed")
        self.assertFalse(hq.passes_min_priority(plain, 1))  # urgent-only watch
        self.assertTrue(hq.passes_min_priority({**plain, "pierces_quiet": True}, 1))
        hq._clock["now"] = None

    def test_followup_due_item_carries_the_flag(self):
        day = hq.time.strftime("%Y-%m-%d", hq.time.localtime(NOW / 1000))
        fus = {"1": {"id": 1, "due": day, "text": "merge #1", "status": "open", "after": "00:00"},
               "2": {"id": 2, "due": day, "text": "check", "status": "open", "decision": 222},
               "3": {"id": 3, "due": day, "text": "digest", "status": "open"}}
        got = {i["why"].split()[0]: i.get("pierces_quiet") for i in items(snapshot(state={"followups": fus}), "followup_due")}
        self.assertEqual(got, {"F1": True, "F2": True, "F3": None})


class WakeBatching(unittest.TestCase):
    def setUp(self):
        hq._clock["now"] = NOW

    def tearDown(self):
        hq._clock["now"] = None

    def test_p1_wakes_at_once_and_p2_waits_for_the_batch_window(self):
        state = {"watch": {"last_wake_ms": NOW - 5 * 60_000}}
        self.assertEqual(hq.wake_reason([_it("needs_input")], state)[0], "p1")
        self.assertIsNone(hq.wake_reason([_it("stuck")], state)[0])
        state["watch"]["last_wake_ms"] = NOW - 16 * 60_000
        self.assertEqual(hq.wake_reason([_it("stuck")], state)[0], "batch")
        self.assertEqual(hq.wake_reason([], state), (None, hq.BATCH_MINUTES))

    def test_finished_turns_without_a_question_only_ride_along(self):
        """finished turns and verified results no longer wake HQ alone, not even as an hourly digest."""
        quiet = _it("finished_unseen", evidence="Done.\nAll tests pass.")
        asking = _it("finished_unseen", evidence="Two options.\nWhich one should I take?")
        state = {"watch": {"last_wake_ms": NOW - 30 * 60_000}}
        self.assertIsNone(hq.wake_reason([quiet], state)[0])          # alone: no wake
        self.assertEqual(hq.wake_reason([asking], state)[0], "batch")  # a question is a real reason
        self.assertEqual(hq.wake_reason([quiet, _it("stuck")], state)[0], "batch")
        state["watch"]["last_wake_ms"] = NOW - 61 * 60_000
        self.assertIsNone(hq.wake_reason([quiet], state)[0])          # no hourly digest either
        self.assertIsNone(hq.wake_reason([quiet], {"watch": {"last_wake_ms": NOW}}, out_of_time=True)[0])
        # task_progress (P3) keeps its digest path
        self.assertEqual(hq.wake_reason([_it("task_progress")], state)[0], "digest")

    def test_too_many_wakes_widen_the_window_and_quiet_hours_hold_p2(self):
        state = {"watch": {"wakes": [NOW - i * 60_000 for i in range(6)], "last_wake_ms": NOW - 20 * 60_000}}
        self.assertEqual(hq.batch_window(state), 30)
        self.assertIsNone(hq.wake_reason([_it("stuck")], state)[0])  # 20 min < the widened 30
        now_hm = hq.time.strftime("%H:%M", hq.time.localtime(NOW / 1000))
        h = int(now_hm[:2])
        spec = f"{h:02d}:00-{(h + 1) % 24:02d}:00"
        late = {"watch": {"quiet": spec, "last_wake_ms": 0}}
        self.assertIsNone(hq.wake_reason([_it("stuck")], late)[0])
        self.assertEqual(hq.wake_reason([_it("ci_failed")], late)[0], "p1")

    def test_brief_folds_quiet_finished_turns_into_one_digest_line(self):
        snap = {"counts": {"workspaces": 1, "attached": 1, "asleep": 0, "agents": {}}, "generated_at": "t",
                "snapshot_id": "1", "errors": [], "wake": {"reason": "digest", "window_min": 30, "widened": True},
                "attention": [_it("finished_unseen", evidence="done"), _it("task_done")]}
        out = hq.brief(snap)
        self.assertIn("wake: digest; batch window widened to 30 min", out)
        self.assertIn("digest · 1 finished turn(s)", out)
        self.assertEqual(out.count("finished_unseen"), 1)


class SourceHealth(TempState):
    def test_two_failed_polls_make_a_p1_item_that_clears_on_success(self):
        s = hq.source_health({}, {"gh_inbox": "401"}, 1000)
        s = hq.source_health(s, {"orca": "ok"}, 2000)  # gh_inbox not polled: unchanged
        self.assertEqual((s["gh_inbox"]["fails"], s["gh_inbox"]["since_ms"]), (1, 1000))
        s = hq.source_health(s, {"gh_inbox": "401 again"}, 3000)
        self.assertEqual((s["gh_inbox"]["fails"], s["gh_inbox"]["since_ms"], s["gh_inbox"]["last_error"]),
                         (2, 1000, "401 again"))
        self.assertEqual(hq.source_health(s, {"gh_inbox": "ok"}, 4000)["gh_inbox"]["fails"], 0)

    def test_blind_source_carries_the_provider_status(self):
        data = copy.deepcopy(FIXTURE)
        data["inbox"] = {"error": "HTTP 502 Bad Gateway"}
        data["provider_status"] = {"gh_inbox": "GitHub status: API delays (investigating)"}
        state = {}
        snapshot(data, state=state)
        data["now_ms"] = NOW + 16 * 60_000  # a transient error counts only after SOURCE_TRANSIENT_MIN
        blind = items(snapshot(data, state=state), "source_blind")
        self.assertIn("API delays", blind[0]["why"])

    def test_no_source_blind_while_the_mac_itself_is_offline(self):
        """Hotspot drops and a sleeping laptop are not a source problem; never wake for them."""
        data = copy.deepcopy(FIXTURE)
        data["inbox"] = {"error": "HTTP 502 Bad Gateway"}
        data["provider_status"] = {"gh_inbox": hq.MAC_OFFLINE + " (1.1.1.1 unreachable)"}
        state = {}
        snapshot(data, state=state)
        data["now_ms"] = NOW + 30 * 60_000
        self.assertFalse(items(snapshot(data, state=state), "source_blind"))

    def test_transient_errors_are_p2_after_15_min_and_auth_errors_p1_after_two_polls(self):
        """A 500, DNS or EOF is not the token: P2 after a while, never a credentials hint."""
        for err in ("HTTP 500 {...}", "<urlopen error [Errno 8] nodename nor servname provided>",
                    "unexpected EOF", "The read operation timed out"):
            data, state = copy.deepcopy(FIXTURE), {}
            data["inbox"] = {"error": err}
            snapshot(data, state=state)
            data["now_ms"] = NOW + 3 * 60_000
            self.assertFalse(items(snapshot(data, state=state), "source_blind"), err)  # 2 polls, 3 min: quiet
            data["now_ms"] = NOW + 15 * 60_000
            blind = items(snapshot(data, state=state), "source_blind")
            self.assertEqual([i["priority"] for i in blind], [2], err)
            self.assertNotIn("gh auth status", blind[0]["why"], err)
            self.assertTrue(blind[0]["key"].endswith(":transient"))
        data, state = copy.deepcopy(FIXTURE), {}
        data["inbox"] = {"error": "HTTP 401: Bad credentials"}
        snapshot(data, state=state)
        data["now_ms"] = NOW + 60_000
        blind = items(snapshot(data, state=state), "source_blind")
        self.assertEqual([i["priority"] for i in blind], [1])
        self.assertIn("gh auth status", blind[0]["why"])

    def test_provider_status_line_reads_statuspage(self):
        self.assertEqual(hq.provider_status_line("GitHub", {"incidents": [{"name": "PR delays", "status": "investigating"}]}),
                         "GitHub status: PR delays (investigating)")
        self.assertEqual(hq.provider_status_line("GitHub", {"incidents": []}), "GitHub status: no open incident")

    def test_source_fix_tells_outages_from_credentials(self):
        self.assertIn("network", hq.source_fix("gh_inbox", "error connecting to api.github.com"))
        self.assertIn("provider", hq.source_fix("gh_inbox", "unexpected end of JSON input"))
        self.assertIn("gh auth status", hq.source_fix("gh_inbox", "HTTP 401: Bad credentials"))
        self.assertIn("orca status", hq.source_fix("orca", "connection refused"))

    def test_only_auth_errors_name_credentials(self):
        for err in ("HTTP 503: Service Unavailable", "HTTP 403: API rate limit exceeded for user ID 1",
                    "something odd happened", "<urlopen error [Errno 8] nodename nor servname provided>"):
            self.assertNotIn("gh auth status", hq.source_fix("gh_inbox", err), err)
            self.assertFalse(hq.source_auth("gh_inbox", err))
        for err in ("HTTP 401: Bad credentials", "HTTP 403: Forbidden",
                    "To get started with GitHub CLI, please run:  gh auth login"):
            self.assertIn("gh auth status", hq.source_fix("gh_inbox", err), err)

    def test_watch_reports_orca_down_instead_of_swallowing_it(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": NOW}))
        with mock.patch.object(hq, "collect", side_effect=RuntimeError("orca: connection refused")), \
                mock.patch.object(hq, "log_action"):
            kind, snap = hq.watch_loop(0.05, 0, 2, notify_user=False, sleep=lambda s: None)
        self.assertEqual(kind, "fresh")
        self.assertEqual(snap["attention"][0]["kind"], "source_blind")
        self.assertIn("orca status", snap["attention"][0]["why"])


def _cond_inbox():
    rev = {"nodes": [{"state": "APPROVED", "submittedAt": "2026-10-21T11:02:00Z", "author": {"login": "peer-dev"}}]}
    return {"authored": {"nodes": [_pr(4309, repository={"nameWithOwner": "acme/web-app"}, latestReviews=rev),
                                   _pr(4310, repository={"nameWithOwner": "acme/web-app"})]},
            "merged": {"nodes": [{"number": 4331, "mergedAt": "2026-10-20T14:58:21Z",
                                  "repository": {"nameWithOwner": "acme/web-app"}}]}}


class ConditionalFollowups(TempState):
    def test_conditions_read_the_data_hq_already_has(self):
        ctx = {"inbox": _cond_inbox()}
        f = {"created_ms": 1000}
        c = hq.followup_condition
        self.assertIn("reviewed by peer-dev", c("pr_reviewed:acme/web-app#4309:peer-dev", ctx, f))
        self.assertIsNone(c("pr_reviewed:acme/web-app#4310:peer-dev", ctx, f))
        self.assertIn("merged", c("pr_merged:acme/web-app#4331", ctx, f))
        self.assertIn("merged", c("pr_reviewed:acme/web-app#4331:x", ctx, f))
        self.assertIsNone(c("pr_merged:acme/web-app#4310", ctx, f))
        self.assertIsNone(c("pr_merged:acme/web-app#1", {"inbox": None}, f))  # no data: not met

    def test_after_holds_it_and_a_met_condition_closes_it_instead_of_firing(self):
        hq._clock["now"] = NOW
        today = hq.local_date()
        now_hm = hq.time.strftime("%H:%M", hq.time.localtime(NOW / 1000))
        later = f"{min(23, int(now_hm[:2]) + 1):02d}:59"
        fu = {"id": 9, "due": today, "text": "ping Pat", "key": None, "repo": "web-app", "status": "open",
              "created_ms": NOW - 3_600_000, "after": later}
        data = copy.deepcopy(FIXTURE)
        data["inbox"] = {"viewer": {"login": "me"}, **_cond_inbox()}
        data["remotes"] = {w["path"]: "git@github.com:acme/web-app.git" for w in data["worktrees"] if w.get("path")}
        state = {"followups": {"9": dict(fu)}}
        self.assertFalse(items(snapshot(data, state=state), "followup_due"))  # before --after
        state["followups"]["9"].update(after=None, unless="pr_reviewed:acme/web-app#4310:peer-dev")
        self.assertTrue(items(snapshot(data, state=state), "followup_due"))   # not reviewed yet: fires
        state["followups"]["9"]["unless"] = "pr_reviewed:acme/web-app#4309:peer-dev"
        self.assertFalse(items(snapshot(data, state=state), "followup_due"))
        self.assertEqual(state["followups"]["9"]["status"], "done")
        self.assertIn("reviewed by peer-dev", state["followups"]["9"]["note"])
        self.assertIn("closed on its own", hq.read_timeline(1)[-1]["text"])
        hq._clock["now"] = None

    def test_cli_validates_after_and_unless(self):
        base = dict(id=None, due="2026-10-21", until=None, text="x", key="k", repo=None, note=None, all=False)
        out = io_capture(lambda: hq.cmd_followup(SimpleNamespace(**base, op="add", after="14:00",
                                                                 unless="pr_merged:acme/web-app#4331")))
        self.assertEqual(json.loads(out), {"id": 1})
        self.assertEqual((hq.load_state()["followups"]["1"]["after"], hq.load_state()["followups"]["1"]["unless"]),
                         ("14:00", "pr_merged:acme/web-app#4331"))
        for bad in ({"after": "2pm", "unless": None}, {"after": None, "unless": "pr_reviewed:#1"}):
            with self.assertRaises(SystemExit):
                hq.cmd_followup(SimpleNamespace(**base, op="add", **bad))


class GraphTest(TempState):
    def inbox(self):
        req = {"nodes": [{"requestedReviewer": {"login": "peer-dev"}}]}
        tl = {"nodes": [{"createdAt": "2026-10-19T13:02:00Z", "requestedReviewer": {"login": "peer-dev"}}]}
        approved = {"nodes": [{"state": "APPROVED", "submittedAt": "2026-10-20T10:00:00Z", "author": {"login": "sam"}}]}
        ms = {"title": "Release 4.1", "dueOn": "2026-10-22T00:00:00Z"}
        return {"viewer": {"login": "me"}, "qa_members": ["qa-one"],
                "authored": {"nodes": [
                    _pr(4309, reviewRequests=req, timelineItems=tl, milestone=ms, tracker=["1219249807681181"]),
                    _pr(4356, reviewDecision="APPROVED", latestReviews=approved, milestone=ms,
                        assignees={"nodes": [{"login": "qa-one"}]}),
                    _pr(4398, baseRefName="b4356", isDraft=True)]},
                "requested": {"nodes": [{"number": 4412, "title": "gate engage", "url": "u", "author": {"login": "rev-bot"},
                                         "repository": {"nameWithOwner": "acme/app"},
                                         "timelineItems": {"nodes": [{"createdAt": "2026-10-21T06:27:09Z",
                                                                      "requestedReviewer": {"login": "me"}}]}}]},
                "merged": {"nodes": []}}

    T = 1792569600000  # 2026-10-21 08:40 local

    def tearDown(self):
        hq._clock["now"] = None
        super().tearDown()

    def test_snapshot_raises_release_risk_the_day_before(self):
        data = copy.deepcopy(FIXTURE)
        data.update(now_ms=self.T, inbox=self.inbox(),
                    remotes={w["path"]: "https://github.com/acme/app" for w in data["worktrees"] if w.get("path")})
        risk = items(snapshot(data), "release_risk")
        self.assertEqual(len(risk), 1)
        self.assertIn("Release 4.1 ships 2026-10-22: 1 of 2 PRs not ready", risk[0]["why"])
        self.assertIn("#4309 (review: peer-dev, QA: no QA assignee)", risk[0]["why"])
        self.assertEqual(risk[0]["worktree_id"], "release:Release 4.1")

    def sync(self, inbox, ok=True, state=None, now=None):
        now = now or self.T
        hq._clock["now"] = now
        policy = {"people": {"pat": {"name": "Pat Lee", "github": "peer-dev"}}}
        snap = {"_graph": {"inbox": inbox, "inbox_ok": ok, "wt_prs": {"acme/app#4356": {"path": "/w/ondine",
                                                                                           "name": "ondine"}}}}
        return hq.graph_sync(snap, state or {"decisions": {"73": {"id": 73, "status": "open", "opened_ms": self.T,
                                                                 "summary": "mailcli re-login", "proposal": "#4309"}}},
                             policy)

    def test_blocked_lists_who_waits_on_whom_since_when(self):
        self.assertEqual(self.sync(self.inbox())["closed"], 0)
        with hq.graph_open() as db:
            lines = hq.graph_blocked(db)
            yar = hq.graph_blocked(db, hq.resolve_person(db, "Pat"))
            show = "\n".join(hq.graph_show(db, hq.resolve_node(db, "#4398")))
        text = "\n".join(lines)
        self.assertIn("waiting on Pat Lee: #4309 pr 4309 — review (since Mon 19.10", text)
        self.assertIn("waiting on qa-one: #4356 pr 4356 — QA", text)
        self.assertIn("waiting on you: #4412 gate engage — your review", text)
        self.assertIn("waiting on you: decision 73: mailcli re-login — go / skip", text)
        self.assertEqual(len(yar), 1)
        self.assertIn("stacked_on → #4356", show)

    def test_a_review_closes_the_wait_and_a_blind_source_closes_nothing(self):
        self.sync(self.inbox())
        later = self.inbox()
        later["authored"]["nodes"][0].update(reviewRequests={"nodes": []}, latestReviews={"nodes": [
            {"state": "APPROVED", "submittedAt": "2026-10-21T11:02:00Z", "author": {"login": "peer-dev"}}]})
        self.assertEqual(self.sync(later, ok=False, now=self.T + 60_000)["closed"], 0)  # gh blind: keep the edges
        res = self.sync(later, now=self.T + 120_000)
        self.assertGreaterEqual(res["closed"], 2)  # review_requested + waits_on review
        with hq.graph_open() as db:
            self.assertFalse(hq.graph_blocked(db, "person:pat"))
            closed = db.execute("select valid_to from edges where type='review_requested' and dst='person:pat'"
                                ).fetchone()[0]
            self.assertEqual(closed, self.T + 120_000)
            show = "\n".join(hq.graph_show(db, "pr:acme/app#4309"))
        self.assertIn("reviewed (state=APPROVED) → Pat Lee", show)
        self.assertIn("until", show)  # the old request is kept, with its end

    def test_release_status_and_the_day_before_risk_item(self):
        hq._clock["now"] = self.T
        rel = hq.release_status(self.inbox(), "2026-10-20")
        self.assertEqual((rel["milestone"], rel["due"], rel["day_before"]), ("Release 4.1", "2026-10-22", "2026-10-21"))
        rows = {r["number"]: r for r in rel["rows"]}
        self.assertEqual(rows[4309]["blocking"], ["review: peer-dev", "QA: no QA assignee"])
        self.assertTrue(rows[4356]["ready"])
        self.assertIsNone(hq.release_status(self.inbox(), "2026-10-23"))  # past: nothing open
        hq._clock["now"] = None


class SmallUpgrades(TempState):

    def test_note_supersedes_hides_the_old_rule_in_recall(self):
        hq._clock["now"] = NOW
        old = json.loads(io_capture(lambda: hq.cmd_note(SimpleNamespace(text="assignee: QA only", repo="web-app",
                                                                         at=None, supersedes=None))))["id"]
        io_capture(lambda: hq.cmd_note(SimpleNamespace(text="assignee: whoever has the PR now", repo="web-app",
                                                       at=None, supersedes=old)))
        rec = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True)))
        self.assertNotIn("assignee: QA only", rec)
        self.assertIn("assignee: whoever has the PR now", rec)
        self.assertEqual(len(hq.read_timeline(1, include_superseded=True)), 2)
        with self.assertRaises(SystemExit):
            hq.cmd_note(SimpleNamespace(text="x", repo=None, at=None, supersedes="nffffff"))
        hq._clock["now"] = None

    def test_suggest_rules_from_repeated_go_and_manual_sends(self):
        hq._clock["now"] = NOW
        decs = {str(i): {"id": i, "status": "done", "key": f"ci_failed:pr:x#{i}:#1@a", "repo": "web-app",
                         "closed_ms": NOW - 3600_000} for i in range(3)}
        log = self.tmp / "a.log"
        ts = hq.time.strftime("%Y-%m-%dT%H:%M:%S", hq.time.localtime(NOW / 1000 - 600))
        log.write_text("\n".join(json.dumps({"ts": ts, "action": "send", "repo": "web-app", "user_asked": True,
                                             "delivered": "yes", "enter": True}) for _ in range(4)))
        approve = {"repo": {"web-app": {"autonomy": "approve", "continue": ["review_requested"]}}}
        out = hq.suggest_rules({"decisions": decs}, log, approve)
        lines = [r["line"] for r in out]
        self.assertIn('[repo.web-app] continue += ["ci_failed"]', lines)
        self.assertTrue(any("prompt to an agent needed your yes 4x" in l for l in lines))
        approve["repo"]["web-app"]["continue"].append("ci_failed")
        self.assertFalse(any("ci_failed" in r["line"] for r in hq.suggest_rules({"decisions": decs}, None, approve)))
        hq._clock["now"] = None

    def test_turn_usage_sums_the_last_turn_once_per_message(self):
        tr = self.tmp / "t.jsonl"
        rows = [{"type": "user", "message": {"content": "old prompt"}},
                {"type": "assistant", "message": {"id": "m0", "usage": {"input_tokens": 999}}},
                {"type": "user", "message": {"content": [{"type": "text", "text": "Stop hook feedback"}]}},
                {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 10, "output_tokens": 5,
                                                                          "cache_read_input_tokens": 100}}},
                {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 10, "output_tokens": 5,
                                                                          "cache_read_input_tokens": 100}}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
                {"type": "assistant", "message": {"id": "m2", "usage": {"input_tokens": 1, "output_tokens": 2,
                                                                          "cache_creation_input_tokens": 50}}}]
        tr.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
        self.assertEqual(hq.turn_usage(str(tr)), {"input": 11, "output": 7, "cache_read": 100, "cache_write": 50,
                                                  "requests": 2, "field_work": {"edits": 0, "remote": 0}})
        self.assertIsNone(hq.turn_usage(str(self.tmp / "missing.jsonl")))

    def test_promoted_ship_brief_points_at_the_scout_report(self):
        t = {"id": "T5", "title": "fix it", "task": "do", "done": "tests pass", "shape": "ship", "deliver": "local",
             "repo": None, "promoted_from": "T3", "scout_report": "/r/T3.md"}
        with mock.patch.object(hq, "load_policy", return_value={}):
            b = hq.task_brief(t)
        self.assertIn("Start from the report of scout T3 at /r/T3.md", b)


class StartBriefFile(TempState):
    def test_start_writes_the_brief_file_and_types_only_the_pointer(self):
        wt = next(w for w in FIXTURE["worktrees"] if w["displayName"] == "Checkout flow redesign")
        args = SimpleNamespace(worktree_id=wt["worktreeId"], repo_id=None, name=None, shape="ship", deliver="local",
                               title="Fix login", task="Fix the flaky\nlogin test.", done="passes 10x", agent="claude",
                               user_asked=True, for_kind=None, decision=None, from_scout=None)
        with mock.patch.object(hq, "DRY_RUN", True), mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture(FIXTURE)):
            out = json.loads(io_capture(lambda: hq.cmd_start(args)))
        brief = (self.tmp / "briefs" / f"{out['task']}.md").read_text()
        self.assertIn("Fix the flaky\nlogin test.", brief)
        self.assertIn("HQ-RESULT: done", brief)
        self.assertEqual(out["pointer"], f"[from OpenHQ] Task {out['task']}: read "
                                         f"{hq.tilde(self.tmp / 'briefs' / (out['task'] + '.md'))} and do it.")


def base_cmd(typed: str) -> str:
    """The typed agent command without the guard flags (asserted on their own in StartGuards)."""
    return typed.split(" --dangerously-skip-permissions")[0].split(" --settings ")[0]


class StartBase(TempState):
    """A dry-run `hq.py start` on the fixture's first non-main worktree."""

    def setUp(self):
        super().setUp()
        self.wt = next(w for w in FIXTURE["worktrees"] if not w.get("isMainWorktree"))

    def start(self, capture=True, policy=None, **kw):
        args = SimpleNamespace(**{**dict(worktree_id=self.wt["worktreeId"], repo_id=None, name=None, shape="scout",
                                         deliver=None, title="HAR check", task="Look at the HAR.", done="report",
                                         agent="claude", user_asked=True, for_kind=None, decision=None,
                                         from_scout=None), **kw})
        with mock.patch.object(hq, "DRY_RUN", True), mock.patch.object(hq, "load_policy", return_value=policy or {}), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture(FIXTURE)):
            return json.loads(io_capture(lambda: hq.cmd_start(args))) if capture else hq.cmd_start(args)

    def test_one_autonomous_start_per_hq_turn_counted_from_the_turn_end_not_the_ack(self):
        """The cap ends at HQ's turn end (`hq_context.ms`), not at an ack: a refused ack once kept every autonomous
        start shut for hours. User-asked, decision and dry-run starts never count."""
        hq._clock["now"] = NOW
        self.addCleanup(hq._clock.update, {"now": None})

        def go(tasks, level="full", decision=None, **st):
            hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            hq.STATE_FILE.write_text(json.dumps({"baseline_ms": 1, "tasks": tasks, **st}))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                try:
                    self.start(capture=False, user_asked=False, decision=decision,
                               policy={"repo": {self.wt["repo"]: {"autonomy": level}}})
                except SystemExit:
                    pass
            text = buf.getvalue().strip()
            return json.loads(text if not text.startswith('{"ok": false') else text.splitlines()[-1])

        auto = {"T1": {"id": "T1", "user_asked": False, "created_ms": NOW - 100_000, "status": "running"}}
        out = go(auto, last_ack_ms=0, hq_context={"ms": NOW - 50_000})  # no ack landed, but the turn ended after T1
        self.assertNotIn("refused", out)
        out = go(auto, last_ack_ms=0, hq_context={"ms": NOW - 200_000})  # T1 is from this very turn
        self.assertIn("on its own this turn", out.get("refused", ""))
        self.assertEqual(hq.refusal_shape(out["refused"])[0], "one autonomous start per turn")
        for extra in ({"user_asked": True}, {"decision": 4}, {"dry_run": True}):
            out = go({"T1": {**auto["T1"], **extra}}, hq_context={"ms": NOW - 200_000})
            self.assertNotIn("refused", out, extra)
        self.assertIn("this turn", go(auto, decision=4, hq_context={"ms": NOW - 200_000}).get("refused", ""))
        self.assertNotIn("refused", go(auto, decision=4, hq_context={"ms": NOW - 200_000},  # a real decision:
                                       decisions={"4": {"id": 4, "status": "open"}}))  # not capped
        out = go(auto, level="approve", decision=4)  # but the autonomy level still needs --user-asked
        self.assertTrue(out.get("refused", "").startswith("ESCALATE"), out)

    def test_start_refuses_the_hq_home_worktree(self):
        out = io.StringIO()
        with mock.patch.object(hq, "HQ_HOME", Path(self.wt["path"])), mock.patch("sys.stdout", out):
            with self.assertRaises(SystemExit) as e:
                self.start(capture=False)
        self.assertEqual(e.exception.code, 2)
        res = json.loads(out.getvalue())
        self.assertFalse(res["ok"])
        self.assertIn("HQ home's own checkout", res["refused"])
        self.assertIn(f"--repo-id {self.wt['repoId']} --name <slug>", res["refused"])


class StartGuards(StartBase):
    """every claude agent gets a deny file, a scout also loses the file tools; flags reach the
    agent only on a typed command, so a new checkout is never Orca's one-step launch; a Telegram scout gets the
    request as quoted data."""

    def typed(self, out):
        cmd = out["would_run"][-1]
        return cmd[cmd.index("--command") + 1]

    def test_scout_gets_the_scout_deny_file_and_no_file_tools(self):
        typed = self.typed(self.start())
        self.assertIn(f"--settings {hq.SCOUT_DENY}", typed)
        self.assertIn("--disallowedTools 'Edit Write NotebookEdit'", typed)
        self.assertNotIn("--dangerously-skip-permissions", typed)  # an existing worktree: no bypass, as on work
        brief = (self.tmp / "briefs" / f"{json.loads(hq.STATE_FILE.read_text())['tasks'].popitem()[0]}.md").read_text()
        self.assertIn("Read-only is enforced here", brief)
        self.assertIn("cat > <path>", brief)

    def test_ship_gets_the_agent_deny_file_only(self):
        typed = self.typed(self.start(shape="ship", deliver="local"))
        self.assertIn(f"--settings {hq.AGENT_DENY}", typed)
        self.assertNotIn("disallowedTools", typed)
        for f in (hq.AGENT_DENY, hq.SCOUT_DENY):  # Artifact and Workflow go in both
            self.assertTrue({"Artifact", "Workflow"} <= set(json.loads(f.read_text())["permissions"]["deny"]), f)

    def test_a_new_checkout_is_typed_and_bypass_is_opt_in(self):
        out = self.start(worktree_id=None, repo_id=self.wt["repoId"], name="w")
        create, term = out["would_run"]
        self.assertNotIn("--agent", create)
        typed = term[term.index("--command") + 1]
        self.assertTrue(typed.startswith("claude --settings "), typed)  # agent_bypass is off by default
        task = json.loads(hq.STATE_FILE.read_text())["tasks"][out["task"]]
        self.assertTrue(typed.endswith(task["guard"]))
        out = self.start(worktree_id=None, repo_id=self.wt["repoId"], name="w2",
                         policy={"default": {"agent_bypass": True}})
        typed = out["would_run"][1][out["would_run"][1].index("--command") + 1]
        self.assertTrue(typed.startswith("claude --dangerously-skip-permissions --settings "), typed)



    def test_a_missing_guard_file_refuses_the_start(self):
        import contextlib
        buf = io.StringIO()
        with mock.patch.object(hq, "SCOUT_DENY", self.tmp / "gone.json"), self.assertRaises(SystemExit) as e, \
                contextlib.redirect_stdout(buf):
            self.start(capture=False)
        self.assertEqual(e.exception.code, 2)
        self.assertIn("gone.json is missing", json.loads(buf.getvalue())["refused"])

    def test_scout_deny_blocks_outward_commands_and_keeps_reads(self):
        deny = json.loads(hq.SCOUT_DENY.read_text())["permissions"]["deny"]
        for rule in ("Bash(gh pr merge:*)", "Bash(gh pr comment:*)", "Bash(git push:*)",
                     "Bash(curl *-X*)", "Bash(curl *--data*)", "Bash(scp:*)", "Bash(*hq.py start*)"):
            self.assertIn(rule, deny)
        for read in ("Bash(ssh:*)", "Bash(curl:*)", "Bash(gh release:*)"):  # logs, GET probes
            self.assertNotIn(read, deny)



class GhProbe(unittest.TestCase):
    """GitHub on but gh logged out: one probe, no PR or inbox lookups, the source reported blind."""

    def test_a_failed_probe_skips_every_lookup(self):
        calls = []

        class Probed(Fixture):
            def gh_problem(self):
                return "not logged in — fix: `gh auth login`"

            def pr(self, path, branch=None):
                calls.append(path)
                return super().pr(path, branch) if hasattr(super(), "pr") else None

            def inbox(self):
                calls.append("inbox")
                return None
        hq._clock["now"] = NOW
        with mock.patch.dict(os.environ, {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}):
            snap = hq.collect(Probed(FIXTURE), state={}, policy=FULL_POLICY)
        self.assertEqual(calls, [])
        self.assertTrue(any("GitHub: " in e for e in snap.get("errors", [])), snap.get("errors"))
        with mock.patch.dict(os.environ, {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}):
            off = hq.collect(Probed(FIXTURE), state={}, policy={**FULL_POLICY, "adapters": {"github": False}})
        self.assertFalse(any("GitHub" in e for e in off.get("errors", [])))


class SweepAllowlist(unittest.TestCase):
    """Every command the Sweep prompt tells the headless run to use is in its --allowedTools, and none is denied."""

    def test_every_sweep_command_is_allowed_and_no_write_is(self):
        import fnmatch
        text = (hq.SCHEDULE_REFS_DIR / "github-sweep.md").read_text()
        block = re.search(r"^## Sweep prompt\s*\n.*?^```[^\n]*\n(.*?)^```", text, re.M | re.S).group(1)
        cmds = re.findall(r"(?:^|\s)(gh (?:api|pr|issue|repo) [^\n]+?)(?=\s*(?:->|\.\s|then|$))", block, re.M)
        cmds = [c.strip().rstrip(".,") for c in cmds if not re.search(r"-X|-f\b|graphql", c)]
        self.assertTrue(any(c.startswith("gh repo list") for c in cmds), cmds)
        self.assertGreaterEqual(sum("--" in c for c in cmds), 3, cmds)  # the three concrete commands of steps 1-2
        allow = [r[5:-1] for r in hq.GITHUB_SWEEP_TOOLS.split(",") if r.startswith("Bash(")]
        deny = json.loads((Path(hq.__file__).resolve().parents[3] / "templates/briefs/sweep-deny.json").read_text())
        deny = [r[5:-1] for r in deny["permissions"]["deny"] if r.startswith("Bash(")]

        def hit(rules, cmd):
            return any(fnmatch.fnmatchcase(cmd, r[:-2] + "*" if r.endswith(":*") else r) for r in rules)
        for c in cmds:
            self.assertTrue(hit(allow, c), f"not allowed: {c}")
            self.assertFalse(hit(deny, c), f"denied: {c}")
        for w in ("gh api repos/o/r/issues/1/comments -f body=x", "gh api -f body=x repos/o/r/issues/1/comments",
                  "gh api -X POST repos/o/r/pulls/1/reviews", "gh api --input f.json repos/o/r/issues",
                  "gh pr comment 1 --body x", "gh repo delete o/r --yes"):
            self.assertTrue(hit(deny, w), f"not denied: {w}")


class StartCreateTimeout(TempState):
    """8 web-app starts failed on hq.py's own 90 s timeout ("failed (124)") while Orca went
    on creating the worktree and started the agent; the await branch only knew `runtime_timeout`."""

    UL = "a0abb6bb-8976-4da8-be6b-bf040bd0dffa"

    def start(self, live_terminals, policy=None, agent="claude"):
        calls = []

        def fake(args, timeout=30):
            calls.append((args[:2], timeout))
            if args[:2] == ["worktree", "create"]:
                raise RuntimeError("orca worktree create --repo id:x failed (124): timeout after 90s: orca worktree create")
            if args[:2] == ["terminal", "list"]:
                return {"terminals": [{"handle": "term_found"}]}
            if args[:2] == ["terminal", "create"]:
                return {"terminal": {"handle": "term_ours"}}
            if args[:2] == ["terminal", "wait"]:
                return {"satisfied": True}
            raise AssertionError(args)
        found = {"id": f"{self.UL}::/w/ul-probe", "path": "/w/ul-probe", "live_terminals": live_terminals}
        args = SimpleNamespace(worktree_id=None, repo_id=self.UL, name="ul-probe", shape="scout", deliver=None,
                               title="probe", task="Look.", done="report", agent=agent, user_asked=True,
                               for_kind=None, decision=None, from_scout=None, account=None)
        with mock.patch.object(hq, "DRY_RUN", False), mock.patch.object(hq, "orca_json", fake), \
                mock.patch.object(hq, "load_policy", return_value=policy or {}), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture(FIXTURE)), \
                mock.patch.object(hq, "await_new_worktree", return_value=found), \
                mock.patch.object(hq, "copy_agent_settings", return_value=[]), \
                mock.patch.object(hq, "do_send", return_value=(0, {"ok": True})):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as e:
                hq.cmd_start(args)  # a real start exits 0/1 after printing
        out = json.loads(buf.getvalue())
        self.assertEqual(e.exception.code, 0 if out.get("ok") else 1)
        return out, calls

    def test_a_124_on_create_ends_ok_with_the_found_handle(self):
        out, calls = self.start(live_terminals=1, agent="codex")  # Orca launched it (one-step create)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["handle"], "term_found")
        task = json.loads(hq.STATE_FILE.read_text())["tasks"][out["task"]]
        self.assertEqual((task["handle"], task["worktree_id"]), ("term_found", f"{self.UL}::/w/ul-probe"))
        self.assertNotIn("status", {k: v for k, v in task.items() if v == "launch_failed"})

    def test_a_guarded_claude_start_types_its_own_agent_after_a_124(self):
        out, calls = self.start(live_terminals=1)  # the create was bare, the live terminal is not our agent
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["handle"], "term_ours")

    def test_no_agent_in_the_found_worktree_starts_one_and_the_timeout_is_per_repo(self):
        out, calls = self.start(live_terminals=0, policy={"repo": {"web-app": {"create_timeout_s": 150}}})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["handle"], "term_ours")
        self.assertIn((["worktree", "create"], 150), calls)
        self.assertEqual(hq.policy_for("web-app", {})["create_timeout_s"], 90)


class ShipBriefMergeOwn(unittest.TestCase):
    """merge_own repos merge, deploy and verify themselves; others are done once CI started."""

    def brief(self, repo, policy):
        t = {"id": "T9", "title": "x", "task": "Fix.", "done": "fixed", "shape": "ship", "deliver": "pr", "repo": repo}
        with mock.patch.object(hq, "load_policy", return_value=policy):
            return hq.task_brief(t)

    def test_merge_own_repos_drop_the_ci_started_line(self):
        b = self.brief("mobile-app", {"repo": {"mobile-app": {"merge_own": True}}})
        self.assertNotIn("done once the push is on the PR and CI has started", b)
        self.assertIn("Merge your green PR yourself", b)
        self.assertIn("review your own diff once", b)
        b = self.brief("web-app", {"repo": {"mobile-app": {"merge_own": True}}})
        self.assertIn("done once the push is on the PR and CI has started", b)
        self.assertNotIn("Merge your green PR yourself", b)

    def test_merge_is_its_own_bash_call(self):
        """Compound `gh pr merge` calls are denied by the auto-mode classifier as «Merge Without Review»."""
        b = self.brief("blog-sites", {"repo": {"blog-sites": {"merge_own": True}}})
        self.assertIn(hq.MERGE_OWN_TEXT, b)
        self.assertIn("run the merge as its own Bash call, with nothing around it", b)
        self.assertNotIn("work login", b)

    def test_merge_own_ci_wait_uses_the_repo_gate_or_the_head_sha_runs(self):
        """`gh pr checks --watch` and a run picked from `gh run list` exit green before the new head's run registers.
        A repo with a pre-merge gate names it; the rest wait on the runs of `--commit <SHA>`, bounded."""
        pol = {"repo": {"web-app": {"merge_own": True, "pre_merge_gate": "`docs/ship.md` step 3"},
                        "mobile-app": {"merge_own": True}}}
        gated, plain = self.brief("web-app", pol), self.brief("mobile-app", pol)
        self.assertIn("with the repo's pre-merge gate (`docs/ship.md` step 3)", gated)
        self.assertNotIn("gh run list --commit", gated)
        self.assertIn("gh run list --commit $SHA", plain)
        self.assertIn("headRefOid", plain)
        self.assertIn("No run for that SHA yet means wait and list again, never green, for up to 10 min", plain)
        self.assertIn("HQ-RESULT: blocked — no CI run for <SHA>", plain)
        self.assertNotIn("pre-merge gate (", plain)
        for b in (gated, plain):
            self.assertIn("never end the turn on a running CI", b)
            self.assertNotRegex(b, r"wait[^.]*`gh pr checks --watch`(?! alone)")  # only ever named as forbidden
            self.assertIn(hq.MERGE_OWN_TEXT, b)


class RecallCap(unittest.TestCase):
    def test_oldest_timeline_rows_go_first_and_headers_stay(self):
        out = ["# r", "## Holds", "- h"] + ["## Last actions"] + [f"- a{i}" for i in range(5)] + \
              ["## Timeline", "### Sat"] + [f"- t{i} " + "x" * 50 for i in range(40)] + ["## deja", "- d"]
        got = hq.recall_cap(list(out), cap=1200)
        text = "\n".join(got)
        self.assertLessEqual(len(text.encode()), 1200)
        self.assertIn("- t39", text)
        self.assertNotIn("- t0 ", text)
        self.assertIn("older rows cut", text)
        for keep in ("## Holds", "- h", "## Timeline", "### Sat", "## deja", "- a4"):
            self.assertIn(keep, text)
        self.assertEqual(hq.recall_cap(list(out), cap=10**6), out)


class FolderTrust(TempState):
    SCREEN = ["Accessing workspace:", "", " /Users/<home>/orca/workspaces/indexnow/probe", "",
              " Quick safety check: Is this a project you created or one you trust? (Like your own code, …",
              " ❯ No, exit", "   Yes, I trust this folder", " Enter to confirm · Esc to cancel"]

    def run_trust(self, path, screen=None):
        sent = []
        src = SimpleNamespace(screen=lambda h: {"tail": screen or self.SCREEN})
        note = hq.accept_folder_trust("term_x", path, src=src, key=lambda d: sent.append(d) or True)
        return note, sent

    def test_answers_yes_only_for_the_checkout_hq_opened(self):
        note, sent = self.run_trust("/Users/<home>/orca/workspaces/indexnow/probe")
        self.assertEqual(sent, ["\x1b[B", "\r"])
        self.assertIn("folder-trust", note)
        self.assertEqual(self.run_trust("/Users/<home>/orca/workspaces/other"), (None, []))
        self.assertEqual(self.run_trust(None), (None, []))
        self.assertEqual(self.run_trust("/p", screen=["/p", "❯ hello"]), (None, []))


class FreshSession(TempState):
    """309 M tokens went to workers after their first `HQ-RESULT: done`."""

    def setUp(self):
        super().setUp()
        self.projects = self.tmp / "projects"
        self.patches.append(mock.patch.object(hq, "CLAUDE_PROJECTS", self.projects))
        self.patches[-1].start()
        self.wpath = "/Users/<home>/orca/workspaces/web-app/fix-login.v2"
        self.state = {"tasks": {"T5": {"id": "T5", "handle": "term_w", "worktree_id": "wt1", "created_ms": 0,
                                       "result": "HQ-RESULT: done — fixed login", "result_ms": 0}}}

    def transcript(self, tokens):
        d = self.projects / re.sub(r"[^a-zA-Z0-9]", "-", self.wpath)
        d.mkdir(parents=True, exist_ok=True)
        rows = [{"type": "user", "message": {"content": "[from OpenHQ] Task T5: read ~/b/T5.md and do it."}},
                {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 10, "cache_read_input_tokens":
                                                                         tokens - 10, "cache_creation_input_tokens": 0}}}]
        (d / "s1.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    def refusal(self, **kw):
        args = send_args(terminal="term_w", text="[from OpenHQ] next: also fix signup", enter=True, **kw)
        return hq.fresh_session_refusal(args, {"path": self.wpath, "worktreeId": "wt1"}, None, self.state)

    def test_a_big_finished_worker_gets_no_new_task(self):
        self.transcript(300_000)
        self.assertEqual(hq.context_tokens(next(self.projects.rglob("*.jsonl"))), 300_000)
        why = self.refusal()
        self.assertIn("300k tokens", why)
        self.assertIn("hq.py start --worktree-id wt1", why)
        self.assertIsNone(self.refusal(same_session=True))  # a question about T5's own unfinished work

    def test_a_small_worker_and_dialog_answers_pass(self):
        self.transcript(120_000)
        self.assertIsNone(self.refusal())
        self.transcript(300_000)
        args = send_args(terminal="term_w", text="1")
        self.assertIsNone(hq.fresh_session_refusal(args, {"path": self.wpath}, None, self.state))

    def test_without_a_transcript_the_prompts_since_done_are_the_proxy(self):
        self.assertIsNone(self.refusal())
        for _ in range(3):
            hq.log_action({"action": "send", "terminal": "term_w", "delivered": "yes", "enter": True})
        self.assertIn("unknown", self.refusal())

    def test_start_in_that_worktree_carries_the_old_result_into_the_brief(self):
        wt = next(w for w in FIXTURE["worktrees"] if w["displayName"] == "Checkout flow redesign")
        (self.tmp / "reports").mkdir()
        (self.tmp / "reports" / "T5.md").write_text("report")
        self.state["tasks"]["T5"].update(worktree_id=wt["worktreeId"], status="running", shape="ship")
        self.state["task_seq"] = 5
        hq.STATE_FILE.write_text(json.dumps(self.state))
        args = SimpleNamespace(worktree_id=wt["worktreeId"], repo_id=None, name=None, shape="ship", deliver="pr",
                               title="Signup", task="Fix signup.", done="green", agent="claude",
                               user_asked=True, for_kind=None, decision=None, from_scout=None)
        with mock.patch.object(hq, "DRY_RUN", True), mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture(FIXTURE)):
            out = json.loads(io_capture(lambda: hq.cmd_start(args)))  # T5 waits on CI only: no dup refusal
        brief = (self.tmp / "briefs" / f"{out['task']}.md").read_text()
        self.assertIn("`HQ-RESULT: done — fixed login`", brief)
        self.assertIn(hq.tilde(self.tmp / "reports" / "T5.md"), brief)


class CycleFormat(unittest.TestCase):
    """350 of 388 snapshot calls were piped into improvised Python."""

    def test_cycle_is_small_and_carries_what_the_cycle_acts_on(self):
        data, _, _ = with_waiting_agent(PERMISSION_SCREEN)
        snap = snapshot(data)
        snap["open_decisions"] = [{"id": 7, "still_current": True}, {"id": 9, "still_current": False}]
        snap["attention"][0]["decision"] = 7
        out = hq.cycle(snap)
        self.assertLessEqual(len(out.encode()), hq.CYCLE_MAX_BYTES)
        self.assertIn(snap["snapshot_id"], out)
        first = snap["attention"][0]
        self.assertIn(f"key {first['key']}", out)
        self.assertIn("· D7", out)
        self.assertIn("! MAYBE RESOLVED decisions (1): 9", out)  # a line for HQ, never a label for the user

    def test_cycle_drops_the_lowest_items_to_stay_under_budget(self):
        snap = snapshot()
        many = [{**snap["attention"][0], "new": True, "priority": 1, "kind": "needs_input", "why": "x" * 200,
                 "key": f"needs_input:{i}:" + "k" * 80} for i in range(40)] if snap["attention"] else []
        snap["attention"] = many or [_it("needs_input", key="k" * 100) for _ in range(40)]
        snap["errors"] = ["boom " * 50] * 6
        out = hq.cycle(snap)
        self.assertLessEqual(len(out.encode()), hq.CYCLE_MAX_BYTES)
        self.assertRegex(out, r"\+\d+ more items: --format json")
        self.assertIn("+2 more errors", out)

    def test_peek_strips_ansi_rules_and_blank_runs(self):
        tail = ["\x1b[1m⏺ Done\x1b[0m  ", "", "", "  result line", "─" * 30, "❯ ", "─" * 30, "", "\x1b]0;title\x07status"]
        self.assertEqual(hq.peek_lines(tail, 10), ["⏺ Done", "", "  result line", "❯", "", "status"])
        self.assertEqual(hq.peek_lines(tail, 3), ["❯", "", "status"])


def local_ms(y, mo, d, h, mi):
    return int(time.mktime((y, mo, d, h, mi, 0, 0, 0, -1)) * 1000)


_GH_SWEEP = next(s for s in hq.build_schedules({"adapters": {"github": True}}) if s["name"] == "github-sweep")
SWEEP_SC = {**_GH_SWEEP, "cron": "7 9-19 * * 1-5", "max_late_h": 3}  # an hourly sweep, the shape the tests pin
SWEEP = [{**SWEEP_SC, "headless": False}]  # the inline path


class Schedules(TempState):
    """SCHEDULES replace the session crons: the watcher raises one P1 `scheduled` item per due slot."""

    def setUp(self):
        super().setUp()
        self.patches.append(mock.patch.object(hq, "SCHEDULES", SWEEP))
        self.patches[-1].start()

    def slot(self, at, **kw):
        t = hq.cron_slot(kw.pop("cron", "7 9-19 * * 1-5"), at, **kw)
        return t and hq.slot_id(t)

    def due(self, state, at):
        hq._clock["now"] = at
        found, upd = hq.schedule_items(state, at)
        hq.merge_updates(state, {"pr_cache": {}, "baseline_ms": at, "schedules": upd})
        return [f"scheduled:{i['name']}:{i['slot']}" for i in found]

    def test_slot_honours_minute_hour_range_and_weekdays(self):
        fri = (2026, 10, 23)  # a Friday
        self.assertEqual(self.slot(local_ms(*fri, 10, 30)), "2026-10-23T10:07")
        self.assertEqual(self.slot(local_ms(*fri, 10, 7)), "2026-10-23T10:07")  # the slot minute itself is due
        self.assertEqual(self.slot(local_ms(*fri, 9, 6)), "2026-10-22T19:07")   # before 9:07: Thursday's last
        self.assertEqual(self.slot(local_ms(2026, 10, 24, 12, 0)), "2026-10-23T19:07")  # Saturday: Friday's last
        self.assertEqual(self.slot(local_ms(2026, 10, 26, 8, 0)), "2026-10-23T19:07")   # Monday before 9
        self.assertEqual(self.slot(local_ms(*fri, 19, 30), forward=True), "2026-10-26T09:07")
        self.assertEqual(self.slot(local_ms(*fri, 9, 50), cron="43 9 * * *"), "2026-10-23T09:43")
        self.assertEqual(self.slot(local_ms(*fri, 9, 0), cron="0,30 8 * * 0,7"), "2026-10-18T08:30")  # Sunday as 0/7
        with self.assertRaises(ValueError):
            hq.cron_parse("7 25 * * *")

    def test_a_daily_schedule_with_max_late_catches_up_when_the_mac_wakes_late(self):
        """the laptop is not always on; the 9:43 mail triage must still run at 13:00."""
        daily = [{"name": "mail-triage", "cron": "43 9 * * *", "prompt": "p", "max_late_h": 14}]
        with mock.patch.object(hq, "SCHEDULES", daily):
            old = {"baseline_ms": 1}  # an existing install whose Mac woke late
            self.assertEqual(self.due(dict(old), local_ms(2026, 10, 24, 13, 0)), ["scheduled:mail-triage:2026-10-24T09:43"])
            self.assertEqual(self.due(dict(old), local_ms(2026, 10, 25, 0, 30)), [])  # 14 h 47 min late: skipped
            self.assertEqual(self.due({}, local_ms(2026, 10, 24, 13, 0)), [])  # a fresh install never fires a stale slot
        self.assertEqual(self.due({}, local_ms(2026, 10, 23, 23, 30)), [])  # the hourly sweep keeps the 3 h default

    def test_a_slot_fires_once_and_stays_until_its_time_runs_out(self):
        state = {"schedules": {"github-sweep": {"last_slot": "2026-10-23T09:07"}}}
        key = "scheduled:github-sweep:2026-10-23T10:07"
        self.assertEqual(self.due(state, local_ms(2026, 10, 23, 10, 6)), [])
        self.assertEqual(self.due(state, local_ms(2026, 10, 23, 10, 8)), [key])
        fired_ms = state["schedules"]["github-sweep"]["fired_ms"]
        self.assertEqual(self.due(state, local_ms(2026, 10, 23, 10, 40)), [key])  # same slot: shown, not re-fired
        self.assertEqual(state["schedules"]["github-sweep"]["fired_ms"], fired_ms)

    def test_missed_slots_collapse_to_the_latest(self):
        state = {"schedules": {"github-sweep": {"last_slot": "2026-10-23T09:07"}}}
        self.assertEqual(self.due(state, local_ms(2026, 10, 23, 12, 30)), ["scheduled:github-sweep:2026-10-23T12:07"])

    def test_a_slot_over_three_hours_late_is_skipped_and_recorded(self):
        state = {"schedules": {"github-sweep": {"last_slot": "2026-10-22T19:07"}}}
        self.assertEqual(self.due(state, local_ms(2026, 10, 24, 12, 0)), [])  # Saturday: Friday 19:07 is 17 h old
        self.assertEqual(state["schedules"]["github-sweep"]["skipped"], "2026-10-23T19:07")
        self.assertEqual(self.due(state, local_ms(2026, 10, 26, 9, 10)), ["scheduled:github-sweep:2026-10-26T09:07"])
        self.assertEqual(self.due({}, local_ms(2026, 10, 23, 13, 0)),
                         ["scheduled:github-sweep:2026-10-23T12:07"])  # a first run fires a recent slot too

    def test_the_watcher_wakes_once_with_the_prompt_and_ack_closes_it(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": NOW}))
        data = {**FIXTURE, "now_ms": local_ms(2026, 10, 23, 10, 8)}
        hq._clock["now"] = data["now_ms"]
        env = {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}
        with mock.patch.dict(os.environ, env), mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "graph_sync", return_value=None), mock.patch.object(hq, "notify"), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture(data)):  # never the live Orca
            kind, snap = hq.watch_loop(0, 0, 1, notify_user=False, src=Fixture(data), sleep=lambda s: None)
            self.assertEqual(kind, "fresh")
            it = items(snap, "scheduled")[0]
            self.assertEqual((it["key"], it["priority"]), ("scheduled:github-sweep:2026-10-23T10:07", 1))
            self.assertIn("★ scheduled · github-sweep: GitHub sweep: spawn a fresh general-purpose agent", hq.brief(snap))
            self.assertEqual(hq.watch_loop(0, 0, 1, notify_user=False, src=Fixture(data), sleep=lambda s: None)[0],
                             "timeout")  # the same slot never wakes twice
            with mock.patch("builtins.print"):
                hq.cmd_snapshot(SimpleNamespace(fixture=None, no_pr=True, no_git=True, no_inbox=True, format="json"))
        st = hq.load_state()
        self.assertIn(it["key"], st["snapshots"][st["last_snapshot_id"]])
        with mock.patch("builtins.print"):
            hq.cmd_ack(SimpleNamespace(snapshot=None))
        st = hq.load_state()
        self.assertEqual(st["schedules"]["github-sweep"]["done_slot"], "2026-10-23T10:07")
        self.assertEqual(hq.schedule_items(st, local_ms(2026, 10, 23, 10, 30))[0], [])  # done: gone
        out = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True)))
        self.assertIn("## Schedules (the watcher runs them", out)
        self.assertIn("- github-sweep: `7 9-19 * * 1-5` · last fire 2026-10-23 10:07 (done) · next Fri 2026-10-23 11:07",
                      out)
        self.assertNotIn("CronCreate", out)

    def test_the_watcher_never_stops_on_quiet_heartbeats_while_schedules_exist(self):
        import io
        for n in range(1, 6):
            err = io.StringIO()
            with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.tmp)}), \
                    mock.patch.object(hq, "HQ_HOME", self.tmp), mock.patch.object(hq, "log_action"), \
                    mock.patch.object(hq.sys, "stdin", SimpleNamespace(read=lambda: "{}")), \
                    mock.patch.object(hq.sys, "stderr", err), \
                    mock.patch.object(hq, "watch_loop", return_value=("timeout", None)), \
                    self.assertRaises(SystemExit) as cm:
                hq.cmd_hook_stop(SimpleNamespace(max_minutes=470))
            self.assertEqual(cm.exception.code, 2)
            self.assertIn("heartbeat", err.getvalue())

    def test_recall_lists_every_schedule_with_its_next_fire(self):
        hq._clock["now"] = local_ms(2026, 10, 24, 12, 0)
        with mock.patch.object(hq, "SCHEDULES", hq.SCHEDULES.__class__(SWEEP + [
                {"name": "mail-triage", "cron": "43 9 * * *", "prompt": "triage"}])):
            out = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True)))
        self.assertIn("- github-sweep: `7 9-19 * * 1-5` · last fire none · next Mon 2026-10-26 09:07", out)
        self.assertIn("- mail-triage: `43 9 * * *` · last fire none · next Sun 2026-10-25 09:43", out)
        self.assertNotIn("Session crons", out)


HEADLESS = [SWEEP_SC]
SLOT = "2026-10-23T10:07"


class HeadlessSchedules(TempState):
    """github-sweep, mail-triage and github-sweep run headless (claude -p in the background); HQ wakes
    only when a run finds action points (`schedule_result`), or when it fails (the old `scheduled` item)."""

    def setUp(self):
        super().setUp()
        self.assertTrue(HEADLESS and HEADLESS[0]["headless"])
        for p in (mock.patch.object(hq, "SCHEDULES", HEADLESS), mock.patch.object(hq, "DRY_RUN", False),
                  mock.patch.object(hq, "SWEEP_CWD", self.tmp / "sweep")):
            self.patches.append(p)
            p.start()
        self.at = local_ms(2026, 10, 23, 10, 8)
        hq._clock["now"] = self.at

    def tearDown(self):
        hq._clock["now"] = None
        super().tearDown()

    def fired_state(self, **run):
        st = {"baseline_ms": self.at, "schedules": {"github-sweep": {"last_slot": SLOT, "fired": SLOT, "fired_ms": self.at}}}
        if run:
            st["schedule_runs"] = {"github-sweep": {"slot": SLOT, **run}}
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps(st))
        return st

    def run_slot(self, reply, code=0, slot=SLOT):
        seen = {}

        def runner(prompt, tools, model=None):
            seen.update(prompt=prompt, tools=tools)
            return code, reply, "boom" if code else ""
        with mock.patch("builtins.print"):
            rc = hq.cmd_schedule_run(SimpleNamespace(name="github-sweep", slot=slot), runner=runner)
        return rc, seen

    def test_two_identical_blocked_runs_pause_the_schedule_until_a_good_run(self):
        self.fired_state(status="running")
        blocked = "SWEEP BLOCKED: the Slack MCP server (plugin:slack:slack) isn't authorized"
        self.assertEqual(self.run_slot(blocked)[0], 1)
        st = hq.load_state()["schedules"]["github-sweep"]
        self.assertEqual((st["fail_count"], st.get("paused_ms")), (1, None))
        self.assertEqual(self.run_slot(blocked)[0], 1)
        state = hq.load_state()
        self.assertTrue(state["schedules"]["github-sweep"]["paused_ms"])
        self.assertEqual(hq.schedule_launches(state, self.at), [])  # no run per slot while paused
        self.assertEqual(hq.schedule_items(state, self.at)[0], [])  # and no `scheduled` fallback either
        (it,) = items(snapshot({**FIXTURE, "now_ms": self.at}, state=copy.deepcopy(state)), "schedule_paused")
        self.assertEqual(it["priority"], 1)
        self.assertIn("/mcp", it["why"])
        self.assertIn("schedule-run --name github-sweep", it["why"])
        snap_upd = {"pr_cache": {}, "baseline_ms": 0, "schedules": {"github-sweep": {"last_slot": "9999", "fired": "9999"}}}
        self.assertEqual(self.run_slot("SEEN 0\nNOTHING FOR THE OWNER", slot="manual-resume")[0], 0)
        state = hq.load_state()
        self.assertNotIn("paused_ms", state["schedules"]["github-sweep"])
        stale = copy.deepcopy(state)
        hq.merge_updates(stale, {**snap_upd, "schedules": {"github-sweep": {"last_slot": "9999", "paused_ms": 1}}})
        self.assertNotIn("paused_ms", stale["schedules"]["github-sweep"])  # a stale snapshot copy never re-pauses

    def test_different_failures_do_not_pause(self):
        self.fired_state(status="running")
        self.run_slot("SWEEP BLOCKED: slack not authorized")
        self.run_slot("", code=1)
        st = hq.load_state()["schedules"]["github-sweep"]
        self.assertEqual(st["fail_count"], 1)
        self.assertNotIn("paused_ms", st)

    def test_a_headless_slot_spawns_one_runner_and_raises_no_scheduled_item(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": NOW}))
        data = {**FIXTURE, "now_ms": self.at}
        env = {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self", "ORCA_AGENT_HOOK_TOKEN": "t",
               "CLAUDE_PROJECT_DIR": "/x/openhq", "CLAUDECODE": "1"}
        popen = mock.Mock(return_value=mock.Mock(pid=4242))
        with mock.patch.dict(os.environ, env), mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "graph_sync", return_value=None), mock.patch.object(hq, "notify"), \
                mock.patch.object(hq.subprocess, "Popen", popen), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture(data)):
            for _ in range(3):  # later polls see the run and start nothing
                kind, snap = hq.watch_loop(0, 0, 1, notify_user=False, src=Fixture(data), sleep=lambda s: None,
                                           run_schedules=True)
                self.assertEqual(items(snap, "scheduled") if snap else [], [])
        self.assertEqual(popen.call_count, 1)
        cmd, kw = popen.call_args[0][0], popen.call_args[1]
        self.assertEqual(cmd[2:], ["schedule-run", "--name", "github-sweep", "--slot", SLOT])
        self.assertTrue(kw["start_new_session"])
        self.assertIs(kw["stdin"], hq.subprocess.DEVNULL)
        for k in ("ORCA_PANE_KEY", "ORCA_AGENT_HOOK_TOKEN", "CLAUDE_PROJECT_DIR", "CLAUDECODE"):
            self.assertNotIn(k, kw["env"])  # the child never reports into HQ's pane
        run = hq.load_state()["schedule_runs"]["github-sweep"]
        self.assertEqual((run["slot"], run["pid"], run["status"]), (SLOT, 4242, "running"))
        self.assertTrue(hq.schedule_log("github-sweep").exists())
        self.assertEqual(hq.schedule_items(hq.load_state(), self.at + 60_000)[0], [])  # running: nothing to show

    def test_claude_p_always_bills_the_subscription_never_the_api(self):
        api = {"ANTHROPIC_API_KEY": "sk-x", "ANTHROPIC_AUTH_TOKEN": "t", "ANTHROPIC_BASE_URL": "https://proxy",
               "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_VERTEX": "1"}
        done = SimpleNamespace(returncode=0, stdout="NO ACTION", stderr="")
        with mock.patch.dict(os.environ, {**api, "CLAUDE_CONFIG_DIR": "/cfg", "PATH": os.environ.get("PATH", "")}), \
                mock.patch.object(hq.subprocess, "run", return_value=done) as run:
            self.assertEqual(hq.run_claude("prompt", "Bash,Read"), (0, "NO ACTION", ""))
            popen = mock.Mock(return_value=mock.Mock(pid=1))
            hq.launch_schedules(self.fired_state(), self.at, popen=popen)
        cmd, kw = run.call_args[0][0], run.call_args[1]
        self.assertEqual(cmd[1:], ["-p", "prompt", "--allowedTools", "Bash,Read", "--permission-mode", "dontAsk",
                                   "--settings", str(hq.SWEEP_DENY)])  # no --model, no effort flag, never --bare
        self.assertEqual(kw["cwd"], str(hq.SWEEP_CWD))
        self.assertIs(kw["stdin"], hq.subprocess.DEVNULL)
        for env in (kw["env"], popen.call_args[1]["env"]):
            self.assertEqual(sorted(set(api) & set(env)), [])
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], "/cfg")  # the account choice stays

    def test_the_watcher_without_run_schedules_never_spawns(self):
        st = self.fired_state()
        with mock.patch.object(hq.subprocess, "Popen") as popen:
            self.assertEqual(hq.schedule_launches(st, self.at), [("github-sweep", SLOT)])
            self.assertEqual(hq.schedule_items(st, self.at)[0], [])
        popen.assert_not_called()

    def test_dry_run_records_the_launch_but_spawns_nothing(self):
        st = self.fired_state()
        popen = mock.Mock()
        with mock.patch.object(hq, "DRY_RUN", True):
            got = hq.launch_schedules(st, self.at, popen=popen)
        popen.assert_not_called()
        self.assertEqual([(g["name"], g["status"]) for g in got], [("github-sweep", "dry_run")])
        self.assertEqual(hq.launch_schedules(st, self.at, popen=popen), [])  # recorded: not again
        self.assertEqual(hq.schedule_items(st, self.at)[0], [])

    def test_parse_github_replies(self):
        r = hq.parse_schedule_reply("github-sweep", "SEEN 3\nNOTHING FOR THE OWNER")
        self.assertEqual((r["count"], r["actions"], r["insights"]), (3, [], []))
        r = hq.parse_schedule_reply("github-sweep", "SEEN 12 · acme/web 0C/2H open (+1 new)\n"
                                    "- ACT acme/web 2 high alerts: #98 #99\n- ASK scribe#4 bob: a review -> u\n"
                                    "- INSIGHT acme/api: CI got slower")
        self.assertEqual((len(r["actions"]), len(r["insights"])), (2, 1))
        self.assertIn(": 12 seen, 1 alerts, 2 for the owner; insights: INSIGHT acme/api",
                      hq.schedule_note_text("github-sweep", r, self.at))
        self.assertIsNone(hq.parse_schedule_reply("github-sweep", "Error: gh auth"))
        self.assertIsNone(hq.parse_schedule_reply("github-sweep", "SEEN 4"))  # cut off after the header
        self.assertIsNone(hq.parse_schedule_reply("github-sweep", "SEEN 4\n- ASK a: b\nNOTHING FOR THE OWNER"))

    def test_a_bare_nothing_for_the_owner_is_a_verdict(self):
        # an empty run may answer only the verdict, or put the header in brackets after it; both are a clean run,
        # not a broken reply (that fell back to the scheduled item and, repeated, paused the schedule at P1)
        for out in ("NOTHING FOR THE OWNER", "**NOTHING FOR THE OWNER**.",
                    "NOTHING FOR THE OWNER\n(SEEN 0: no new notifications)"):
            r = hq.parse_schedule_reply("github-sweep", out)
            self.assertIsNotNone(r, out)
            self.assertEqual((r["actions"], r["insights"]), ([], []))
        self.assertEqual(hq.parse_schedule_reply("github-sweep", "NOTHING FOR THE OWNER\n(SEEN 0: none)")["count"], 0)
        r = hq.parse_schedule_reply("github-sweep", "NOTHING FOR THE OWNER")
        self.assertIsNone(r["count"])
        self.assertIn(": ? seen, 0 alerts, 0 for the owner", hq.schedule_note_text("github-sweep", r, self.at))
        self.assertIsNone(hq.parse_schedule_reply("github-sweep", "- ASK a: b"))  # action lines still need the header

    def test_action_points_raise_one_p1_schedule_result_that_ack_closes(self):
        self.fired_state(status="running", started_ms=self.at, pid=1)
        rc, _ = self.run_slot('SEEN 1\n- ASK acme/web#4 sam https://x/p1: the copy → '
                              'draft: "on it"')
        self.assertEqual(rc, 0)
        self.assertRegex(hq.read_timeline(1)[-1]["text"], r"^github-sweep 2026-10-23T\S+: 1 seen, 0 alerts, 1 for the owner$")
        data = {**FIXTURE, "now_ms": self.at + 60_000}
        env = {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}

        def snap():
            hq._clock["now"] = data["now_ms"]
            with mock.patch.dict(os.environ, env), mock.patch.object(hq, "load_policy", return_value={}), \
                    mock.patch.object(hq, "LiveSource", lambda: Fixture(data)), mock.patch("builtins.print"):
                hq.cmd_snapshot(SimpleNamespace(fixture=None, no_pr=True, no_git=True, no_inbox=True, format="json"))
            st = hq.load_state()
            return st, [k for k in st["snapshots"][st["last_snapshot_id"]] if k.startswith("schedule")]
        st, keys = snap()
        self.assertEqual(keys, [f"schedule_result:github-sweep:{SLOT}"])  # one item, no `scheduled` fallback
        it = hq.schedule_result_items(st, data["now_ms"])[0]
        self.assertEqual(it["prio"], 1)
        self.assertIn("1 action point(s): ASK acme/web#4 sam", it["why"])
        self.assertTrue(hq.wake_reason([{**_it("schedule_result"), "priority": 1}], st)[0])
        self.assertEqual(list(st["obligations"]), [hq.act_key("github-sweep", "ASK acme/web#4 sam https://x/p1: the copy → "
                                                                              'draft: "on it"')])
        with mock.patch("builtins.print"):
            hq.cmd_ack(SimpleNamespace(snapshot=None, force_unlinked=True))  # its ACT line is an unlinked obligation
        self.assertIn("ack --force-unlinked: 1 new obligation", hq.read_timeline(1)[-1]["text"])
        st, keys = snap()
        self.assertEqual(keys, [])
        self.assertFalse(st.get("schedule_results"))

    def test_insights_only_are_a_p3_line_that_does_not_wake(self):
        st = {"schedule_results": {"mail-triage:x": {"name": "mail-triage", "slot": "x", "at_ms": self.at,
                                                     "actions": [], "insights": ["INSIGHT a: b"], "lines": []}}}
        it = hq.schedule_result_items(st, self.at)[0]
        self.assertEqual(it["prio"], 3)
        self.assertGreater(it["prio"], hq.watch_conf({})["min_priority"])  # below the watcher's bar: briefing only

    def test_a_failed_run_falls_back_to_the_scheduled_item(self):
        for reply, code in (("Sorry, the Slack tools are not available.", 0), ("", 1)):
            with self.subTest(code=code):
                self.fired_state(status="running", started_ms=self.at, pid=1)
                rc, _ = self.run_slot(reply, code)
                self.assertEqual(rc, 1)
                st = hq.load_state()
                self.assertEqual(st["schedule_runs"]["github-sweep"]["status"], "failed")
                self.assertNotIn("done_slot", st["schedules"]["github-sweep"])
                found = hq.schedule_items(st, self.at)[0]
                self.assertEqual([(i["name"], i["slot"]) for i in found], [("github-sweep", SLOT)])
                self.assertIn("[headless run failed", found[0]["prompt"])
                self.assertIn("GitHub sweep: spawn a fresh general-purpose agent", found[0]["prompt"])
                self.assertEqual(hq.schedule_launches(st, self.at), [])  # never retried headless
                self.assertFalse([e for e in hq.read_timeline(1) if e["kind"] == "note"])  # HQ writes the note

    def test_a_run_that_went_silent_falls_back_too(self):
        st = self.fired_state(status="running", started_ms=self.at, pid=1)
        self.assertEqual(hq.schedule_items(st, self.at + 10 * 60_000)[0], [])
        found = hq.schedule_items(st, self.at + (hq.SCHEDULE_RUN_STALE_MIN + 1) * 60_000)[0]
        self.assertIn("[headless run went silent", found[0]["prompt"])

    def test_a_manual_run_never_touches_the_slot_bookkeeping(self):
        st = self.fired_state(status="running", started_ms=self.at, pid=1)
        rc, _ = self.run_slot("SEEN 0\nNOTHING FOR THE OWNER", slot="test-manual")
        self.assertEqual(rc, 0)
        after = hq.load_state()
        self.assertEqual(after["schedules"], st["schedules"])
        self.assertEqual(after["schedule_runs"], st["schedule_runs"])

    def test_a_late_result_after_hq_ran_the_fallback_is_dropped(self):
        st = self.fired_state(status="failed", started_ms=self.at)
        st["schedules"]["github-sweep"]["done_slot"] = SLOT  # HQ acked the fallback item
        hq.STATE_FILE.write_text(json.dumps(st))
        rc, _ = self.run_slot("SEEN 1\n- ASK a in b: c")
        self.assertEqual(rc, 0)
        self.assertFalse(hq.load_state().get("schedule_results"))
        self.assertFalse([e for e in hq.read_timeline(1) if e["kind"] == "note"])

    def test_the_prompt_blocks_of_all_three_references_fill_in(self):
        hq._clock["now"] = self.at
        with mock.patch.object(hq, "SCHEDULES", ALL_SCHEDULES):
            for name in ("github-sweep",):
                prompt, cp = hq.schedule_prompt(name, {})
                self.assertNotIn("<checkpoint", prompt)
                self.assertNotIn("<ISO time from HQ>", prompt)
                self.assertNotIn("<threads HQ waits on", prompt)
                self.assertIn("Reply with at most", prompt)
            self.assertIn("since=" + hq.schedule_checkpoint("github-sweep"), hq.schedule_prompt("github-sweep", {})[0])
            self.assertIn("Also check: none.", hq.schedule_prompt("github-sweep", {})[0])


IDLE = [s for s in hq.SCHEDULES if s["name"] == "idle-prs"]
THU = local_ms(2026, 10, 22, 10, 5)  # the idle-prs slot on Thu 22.10
IDLE_SLOT = "2026-10-22T10:05"


class IdlePrs(TempState):
    """a weekday 10:05 in-process check of the owner's PRs waiting 2+ working days on a
    reviewer / QA; one P1 `schedule_result` only when something crosses the line, silent otherwise."""

    T = GraphTest.T  # Wed 21.10 08:40 (GraphTest.sync reads it)

    def setUp(self):
        super().setUp()
        self.assertTrue(IDLE and IDLE[0]["local"] == "idle_prs" and IDLE[0]["cron"] == "5 10 * * 1-5")
        for p in (mock.patch.object(hq, "SCHEDULES", IDLE), mock.patch.object(hq, "DRY_RUN", False)):
            self.patches.append(p)
            p.start()

    def tearDown(self):
        hq._clock["now"] = None
        super().tearDown()

    def build(self, at=GraphTest.T):
        inbox = GraphTest.inbox(self)
        inbox["authored"]["nodes"][2]["reviewRequests"] = {"nodes": [{"requestedReviewer": {"login": "sam"}}]}
        inbox["authored"]["nodes"][2]["timelineItems"] = {"nodes": [{"createdAt": "2026-10-15T09:00:00Z",
                                                                      "requestedReviewer": {"login": "sam"}}]}
        GraphTest.sync(self, inbox, now=at)  # #4398: a draft waiting on a review, never listed; D73 waits on you

    def idle(self, at, state=None):
        hq._clock["now"] = at
        with hq.graph_open() as db:
            return [(r["pr"], r["login"], r["role"], r["waiting_wd"]) for r in hq.idle_prs(state or {}, db, at)]

    def test_working_days_count_weekdays_only(self):
        wd = hq.working_days
        self.assertEqual(wd(local_ms(2026, 10, 22, 15, 0), local_ms(2026, 10, 26, 10, 5)), 2)  # Thu -> Mon: Fri, Mon
        self.assertEqual(wd(local_ms(2026, 10, 23, 14, 0), local_ms(2026, 10, 26, 10, 0)), 1)  # Fri -> Mon
        self.assertEqual(wd(local_ms(2026, 10, 23, 14, 0), local_ms(2026, 10, 27, 10, 5)), 2)  # Fri -> Tue
        self.assertEqual(wd(local_ms(2026, 10, 24, 11, 0), local_ms(2026, 10, 26, 10, 5)), 1)  # Sat -> Mon
        self.assertEqual(wd(local_ms(2026, 10, 23, 9, 0), local_ms(2026, 10, 25, 20, 0)), 0)   # the weekend adds 0
        self.assertEqual(wd(local_ms(2026, 10, 26, 9, 0), local_ms(2026, 10, 26, 18, 0)), 0)   # same day
        self.assertEqual(wd(local_ms(2026, 10, 19, 9, 0), local_ms(2026, 10, 26, 9, 0)), 5)    # a whole week
        self.assertEqual(wd(None, THU), 0)

    def test_lists_waits_on_others_past_two_working_days_and_skips_you_drafts_and_holds(self):
        self.build()
        # Wed 21.10: the review asked Mon 19.10 is 2 wd old; QA since Tue 20.10 only 1; #4412 waits on you
        self.assertEqual(self.idle(GraphTest.T), [(4309, "peer-dev", "review", 2)])
        self.assertEqual(self.idle(THU), [(4309, "peer-dev", "review", 3), (4356, "qa-one", "QA", 2)])
        with hq.graph_open() as db:  # the draft's wait is in the graph, and 5 wd old: skipped as a draft only
            draft = [w for w in hq.graph_waits(db) if w["src"].endswith("#4398")]
        self.assertEqual([(w["login"], w["draft"], hq.working_days(w["since"], THU)) for w in draft],
                         [("sam", True, 5)])
        hold = {"holds": {"1": {"id": 1, "refs": ["#4309"], "reason": "paused", "status": "open"}}}
        self.assertEqual(self.idle(THU, hold), [(4356, "qa-one", "QA", 2)])
        with hq.graph_open() as db:
            rows = hq.idle_prs({}, db, THU)
        actions, lines = hq.idle_prs_lines(rows)
        self.assertEqual(len(actions), 2)  # one line per person
        self.assertTrue(actions[0].startswith("ASK ping Pat Lee (peer-dev): #4309 pr 4309 "
                                              "(review, 3 wd, never pinged, task 1219249807681181)"))
        self.assertTrue(lines[-1].startswith("PROPOSAL: one decision: post a short ping on each PR"))
        out = io_capture(lambda: hq.cmd_idle_prs(SimpleNamespace(json=False)))  # the clock is still Thu
        self.assertIn("IDLE PRS 2 PR(s) on 2 person(s)", out)

    def test_idle_prs_skips_the_qa_ping_while_human_review_threads_are_open(self):
        inbox = GraphTest.inbox(self)  # #4356: approved 20.10, QA qa-one assigned
        inbox["authored"]["nodes"][1]["openThreads"] = {"nodes": [_thread("T1", "sam"),
                                                                   _thread("T2", "github-actions")]}
        # QA also asked as a reviewer (qa-two requested + assigned): that wait is a QA ping too
        inbox["authored"]["nodes"][1]["reviewRequests"] = {"nodes": [{"requestedReviewer": {"login": "qa-one"}}]}
        inbox["authored"]["nodes"][1]["timelineItems"] = {"nodes": [{"createdAt": "2026-10-19T13:02:00Z",
                                                                      "requestedReviewer": {"login": "qa-one"}}]}
        GraphTest.sync(self, inbox)
        self.assertEqual(self.idle(THU), [(4309, "peer-dev", "review", 3)])  # no QA ping for #4356
        with hq.graph_open() as db:
            mine = "\n".join(hq.graph_blocked(db, "person:me"))
        self.assertIn("waiting on you: #4356 pr 4356 — open review threads", mine)
        inbox["authored"]["nodes"][1]["openThreads"]["nodes"][0]["isResolved"] = True  # resolved: the wait is back
        GraphTest.sync(self, inbox)
        self.assertEqual(self.idle(THU), [(4309, "peer-dev", "review", 3), (4356, "qa-one", "review", 3)])

    def test_ping_log_restarts_the_clock_for_that_pr_and_person(self):
        self.build()
        hq._clock["now"] = THU
        with mock.patch("builtins.print"):  # an alias resolves to the GitHub login
            hq.cmd_ping_log(SimpleNamespace(pr="#4309", person="Pat", at="2026-10-22T10:30:00"))
        st = hq.load_state()
        self.assertEqual(st["pings"]["4309:peer-dev"]["last_ms"], local_ms(2026, 10, 22, 10, 30))
        self.assertIn("pinged peer-dev on #4309", hq.read_timeline(7)[-1]["text"])
        self.assertEqual([r[0] for r in self.idle(THU + 3_600_000, st)], [4356])
        self.assertEqual([r[0] for r in self.idle(local_ms(2026, 10, 23, 10, 5), st)], [4356])  # Fri: 1 wd
        hq._clock["now"] = local_ms(2026, 10, 26, 10, 5)
        with hq.graph_open() as db:  # Mon: Fri + Mon since the ping
            rows = hq.idle_prs(st, db)
        self.assertEqual([(r["pr"], r["waiting_wd"]) for r in rows], [(4309, 5), (4356, 4)])
        self.assertIn("(review, 5 wd, last ping 22.10, task", hq.idle_prs_lines(rows)[0][0])

    def fire(self, at):
        """The watcher's part: fire the slot (collect -> merge), then the in-process run after the graph sync."""
        hq._clock["now"] = at
        with hq.locked_state() as st:
            hq.merge_updates(st, {"pr_cache": {}, "baseline_ms": at, "schedules": hq.schedule_items(st, at)[1]})
        return hq.run_local_schedules(at)

    def test_nothing_over_the_line_closes_the_slot_without_an_item(self):
        self.build()  # Wed 21.10: only #4309 crosses, and it is on hold
        hq.STATE_FILE.write_text(json.dumps({"holds": {"1": {"id": 1, "refs": ["#4309"], "reason": "paused",
                                                             "status": "open"}}}))
        at, slot = local_ms(2026, 10, 21, 10, 6), "2026-10-21T10:05"
        got = self.fire(at)
        self.assertEqual([(g["slot"], g["status"], g["actions"]) for g in got], [(slot, "done", 0)])
        st = hq.load_state()
        self.assertEqual(st["schedules"]["idle-prs"]["done_slot"], slot)
        self.assertFalse(st.get("schedule_results"))
        self.assertEqual(hq.schedule_items(st, at + 60_000)[0], [])     # no `scheduled` fallback
        self.assertEqual(hq.schedule_result_items(st, at + 60_000), [])  # nothing wakes
        self.assertEqual(self.fire(at + 60_000), [])                     # the slot runs once
        self.assertEqual(hq.read_timeline(1)[-1]["text"],
                         "idle-prs 2026-10-21: 0 PR(s) on 0 person(s) over 2 working days")

    def test_a_crossing_raises_one_p1_item_per_slot_that_wakes_once_and_ack_closes(self):
        self.build()
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": NOW}))
        data = {**FIXTURE, "now_ms": THU + 60_000, "inbox": GraphTest.inbox(self),
                "remotes": {w["path"]: "https://github.com/acme/app" for w in FIXTURE["worktrees"] if w.get("path")}}
        env = {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}

        def watch():
            hq._clock["now"] = data["now_ms"]
            with mock.patch.dict(os.environ, env), mock.patch.object(hq, "load_policy", return_value={"adapters": {"github": True}}), \
                    mock.patch.object(hq, "graph_sync", return_value=None), mock.patch.object(hq, "notify"), \
                    mock.patch.object(hq, "LiveSource", lambda: Fixture(data)):
                return hq.watch_loop(0, 0, 1, notify_user=False, src=Fixture(data), sleep=lambda s: None,
                                     run_schedules=True)
        inbox = data.pop("inbox")
        watch()  # no GitHub inbox this poll: the slot fires, but the check waits (no stale graph)
        self.assertNotIn("idle-prs", hq.load_state().get("schedule_runs") or {})
        data["inbox"] = inbox
        kind, snap = watch()  # this poll fires the slot and runs the check after the graph sync (inbox ok)
        self.assertEqual([i for i in (snap or {}).get("attention", []) if i["kind"].startswith("schedule")], [])
        st = hq.load_state()
        self.assertEqual(st["schedule_runs"]["idle-prs"]["actions"], 2)
        self.assertEqual(list(st["schedule_results"]), [f"idle-prs:{IDLE_SLOT}"])
        kind, snap = watch()  # the next poll shows it: one P1 item, it wakes
        self.assertEqual(kind, "fresh")
        got = [i for i in snap["attention"] if i["kind"].startswith("schedule")]
        self.assertEqual([(i["key"], i["priority"]) for i in got], [(f"schedule_result:idle-prs:{IDLE_SLOT}", 1)])
        self.assertIn("2 action point(s): ASK ping Pat Lee (peer-dev): #4309", got[0]["why"])
        self.assertIn("PROPOSAL: one decision", got[0]["evidence"])
        self.assertIn("P1 schedule result · idle-prs: IDLE PRS 2 PR(s)", hq.brief(snap))
        self.assertEqual(watch()[0], "timeout")  # the same item never wakes twice
        data["now_ms"] += 60_000
        with mock.patch.dict(os.environ, env), mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture(data)), mock.patch("builtins.print"):
            hq.cmd_snapshot(SimpleNamespace(fixture=None, no_pr=True, no_git=True, no_inbox=True, format="json"))
            with self.assertRaises(SystemExit):  # its ACT lines are unlinked obligations: the ack gate refuses
                hq.cmd_ack(SimpleNamespace(snapshot=None))
            hq.cmd_ack(SimpleNamespace(snapshot=None, force_unlinked=True))
        st = hq.load_state()
        self.assertFalse(st.get("schedule_results"))
        self.assertTrue(all(r["reported_ms"] and not r["closed_ms"] for r in st["obligations"].values()))
        self.assertEqual(hq.schedule_result_items(st, data["now_ms"]), [])
        self.assertEqual(hq.run_local_schedules(data["now_ms"]), [])  # done for this slot
        self.assertIn("idle-prs 2026-10-22: 2 PR(s) on 2 person(s) over 2 working days: #4309 peer-dev",
                      " ".join(e["text"] for e in hq.read_timeline(1)))

    def test_a_failed_check_falls_back_to_the_scheduled_item(self):
        with mock.patch.dict(hq.LOCAL_SCHEDULES, {"idle_prs": mock.Mock(side_effect=hq.sqlite3.OperationalError("locked"))}):
            got = self.fire(THU + 60_000)
        self.assertEqual(got[0]["status"], "failed")
        found = hq.schedule_items(hq.load_state(), THU + 120_000)[0]
        self.assertEqual([(i["name"], i["slot"]) for i in found], [("idle-prs", IDLE_SLOT)])
        self.assertIn("[local run failed: OperationalError: locked", found[0]["prompt"])
        self.assertIn("run `hq.py idle-prs`", found[0]["prompt"])


ALL_SCHEDULES = list(hq.SCHEDULES)


class QuietKinds(unittest.TestCase):
    """30 of 36 HQ wakes had nothing for the owner; verified results ride along, never wake alone."""

    def setUp(self):
        hq._clock["now"] = NOW

    def tearDown(self):
        hq._clock["now"] = None

    def test_quiet_kinds_never_wake_alone_but_ride_along(self):
        state = {"watch": {"last_wake_ms": NOW - 300 * 60_000, "last_digest_ms": 0}}
        for kind in hq.QUIET_KINDS:
            self.assertIsNone(hq.wake_reason([_it(kind)], state)[0], kind)
            self.assertIsNone(hq.wake_reason([_it(kind)], state, out_of_time=True)[0], kind)
        both = [_it("task_done"), _it("finished_unseen", evidence="done")]
        self.assertIsNone(hq.wake_reason(both, state)[0])
        for kind in ("task_unmet", "ci_failed", "needs_input", "schedule_result"):
            self.assertEqual(hq.wake_reason(both + [_it(kind)], state)[0], "p1", kind)
        for kind in ("pr_comment", "followup_due", "stuck"):
            self.assertEqual(hq.wake_reason(both + [_it(kind)], state)[0], "batch", kind)


class AutoFixture(hq.FixtureSource):
    def __init__(self, data):
        self.d = data

    def me(self):
        return "me"

    def my_review(self, pr, me):
        return False


H = 3_600_000


def _ac_data():
    """Workspaces under WORKSPACES_ROOT: an idle shell, a fresh shell, a finished agent pane, an agent with an open
    task, a main checkout's shell, a notes shell, and a merged clean workspace without terminals."""
    root = hq.WORKSPACES_ROOT / "web-app"

    def wt(name, **kw):
        return {"worktreeId": f"r::{root / name}", "displayName": name, "repo": "web-app", "path": str(root / name),
                "branch": f"refs/heads/{name}", "agents": [], "lastActivityAt": NOW - 10 * H,
                "isMainWorktree": False, "isPinned": False, **kw}

    def term(h, w, out=NOW - 4 * H, agent=False):
        return {"handle": h, "tabId": h, "leafId": "l", "worktreeId": w["worktreeId"], "connected": True,
                "writable": True, "orphaned": False, "lastOutputAt": out, "agentIdentity": "claude" if agent else None}

    def agent(h, ended=NOW - 3 * H):
        return {"paneKey": f"{h}:l", "state": "done", "agentType": "claude", "stateStartedAt": ended,
                "mainAgent": {"state": "done", "stateStartedAt": ended}}

    ws = {n: wt(n) for n in ("shell-old", "shell-new", "finished", "busy", "merged")}
    ws["main"] = wt("main", isMainWorktree=True)
    ws["notes"] = wt("notes", repo="notes", path=f"{_ISO}/notes")
    ws["finished"]["agents"] = [agent("t_fin")]
    ws["busy"]["agents"] = [agent("t_busy")]
    terms = [term("t_shell_old", ws["shell-old"]), term("t_shell_new", ws["shell-new"], out=NOW - H),
             term("t_fin", ws["finished"], agent=True), term("t_busy", ws["busy"], agent=True),
             term("t_main", ws["main"]), term("t_notes", ws["notes"])]
    data = {"now_ms": NOW, "worktrees": list(ws.values()), "terminals": terms,
            "screens": {h: {"tail": ["✻ done", "─" * 10, "❯", "─" * 10], "draft": "ls x"} for h in ("t_fin", "t_busy")},
            "git": {w["path"]: f"## {w['displayName']}...origin/{w['displayName']}\n" for w in ws.values()},
            "cleanup": {ws["merged"]["path"]: CleanupTest.facts(None)}}
    state = {"tasks": {"T1": {"id": "T1", "handle": "t_fin", "worktree_id": ws["finished"]["worktreeId"],
                              "status": "done"},
                       "T2": {"id": "T2", "handle": "t_busy", "worktree_id": ws["busy"]["worktreeId"],
                              "status": "running"}}}
    return data, state, ws


class AutoCleanup(TempState):
    """close terminals and remove workspaces no longer needed, on the watcher's poll."""

    def setUp(self):
        super().setUp()
        hq._clock["now"] = NOW
        self.data, state, self.ws = _ac_data()
        hq.STATE_FILE.write_text(json.dumps(state))

    def tearDown(self):
        hq._clock["now"] = None
        super().tearDown()

    def run_auto(self, policy=None):
        with mock.patch.object(hq, "DRY_RUN", True), mock.patch.object(hq, "run", side_effect=AssertionError("run")):
            return hq.auto_cleanup(AutoFixture(self.data), policy or {"auto_cleanup": {"enabled": True}})

    def test_policy_defaults_overrides_and_off_switch(self):
        self.assertEqual(hq.auto_conf({}), hq.AUTO_CLEANUP_DEFAULTS)
        self.assertFalse(hq.auto_conf({})["enabled"])  # off unless policy.toml turns it on
        conf = hq.auto_conf({"auto_cleanup": {"shell_idle_h": 5, "agent_idle_h": "2", "enabled": "no"}})
        self.assertEqual((conf["shell_idle_h"], conf["agent_idle_h"], conf["enabled"]), (5, 2, False))  # "no" is not a bool
        self.assertIn("disabled", self.run_auto({"auto_cleanup": {"enabled": False}})["skipped"])

    def test_first_run_only_arms_then_dry_run_acts_without_touching_orca(self):
        first = self.run_auto()
        self.assertFalse(first["armed"])
        self.assertEqual(first["closed"] + first["removed"], [])
        self.assertEqual({t["handle"] for t in first["would_close"]}, {"t_shell_old"})  # agent pane: line seen once
        self.assertEqual([c["workspace"] for c in first["would_remove"]], ["merged"])
        hq._clock["now"] = NOW + 3 * H  # next runs: the finished pane's input line stayed the same for 3 h
        second = self.run_auto()
        self.assertTrue(second["armed"])
        self.assertEqual({t["handle"] for t in second["closed"]}, {"t_shell_old", "t_fin", "t_shell_new"})
        self.assertEqual([r["workspace"] for r in second["removed"]], ["merged"])
        self.assertTrue(all(r["dry_run"] for r in second["removed"]))
        closed = {t["handle"] for t in second["closed"]}
        self.assertFalse(closed & {"t_busy", "t_main", "t_notes"})  # open task, main checkout, notes

    def test_agent_pane_waits_for_an_unchanged_input_line_and_respects_blockers(self):
        st = json.loads(hq.STATE_FILE.read_text())
        st["auto_cleanup"] = {"armed_ms": 0, "drafts": {"t_fin": {"draft": "ls x", "since_ms": NOW - 3 * H}}}
        hq.STATE_FILE.write_text(json.dumps(st))
        self.assertIn("t_fin", {t["handle"] for t in self.run_auto()["closed"]})
        cases = (("draft changed", lambda d, s: d["screens"]["t_fin"].update(draft="please also")),
                 ("dialog", lambda d, s: d["screens"]["t_fin"].update(tail=PERMISSION_SCREEN)),
                 ("dirty", lambda d, s: d["git"].update({self.ws["finished"]["path"]: "## f\n M a.py\n"})),
                 ("open decision", lambda d, s: s.update(decisions={"1": {"id": 1, "status": "open",
                                                                          "key": "needs_input:t_fin:l:1"}})),
                 ("task not closed", lambda d, s: s["tasks"]["T1"].update(status="running")))
        for label, change in cases:
            data, base, _ = _ac_data()
            base["auto_cleanup"] = {"armed_ms": 0, "drafts": {"t_fin": {"draft": "ls x", "since_ms": NOW - 3 * H}}}
            change(data, base)
            hq.STATE_FILE.write_text(json.dumps(base))
            self.data = data
            self.assertNotIn("t_fin", {t["handle"] for t in self.run_auto()["closed"]}, label)

    def test_actions_become_a_ride_along_report_item(self):
        self.run_auto()
        snap = snapshot(state=json.loads(hq.STATE_FILE.read_text()))
        got = items(snap, "auto_cleanup")
        self.assertEqual(len(got), 1)
        self.assertIn("armed, nothing done yet", got[0]["why"])
        self.assertIsNone(hq.wake_reason(got, {"watch": {}})[0])

    def test_a_big_backlog_is_one_item_instead_of_per_repo_hints(self):
        hint = mock.patch.object(hq, "cleanup_snapshot_items", return_value=[("web-app", ["old-one"])])
        cases = (("small", {"ms": NOW, "count": 3, "gb": 2.0, "unknown": 0}, 0, 1),
                 ("many", {"ms": NOW, "count": 12, "gb": 4.0, "unknown": 2}, 1, 0),
                 ("big", {"ms": NOW, "count": 2, "gb": 25.0, "unknown": 0}, 1, 0),
                 ("stale", {"ms": NOW - 25 * H, "count": 40, "gb": 90.0, "unknown": 0}, 0, 1))
        for label, bl, n_backlog, n_hint in cases:
            with hint:
                snap = snapshot(state={"auto_cleanup": {"backlog": bl}})
            got = items(snap, "cleanup_backlog")
            self.assertEqual((len(got), len(items(snap, "cleanup_candidate"))), (n_backlog, n_hint), label)
            if got:
                self.assertIn(f"{bl['count']} removable workspace(s)", got[0]["why"])
                self.assertEqual(hq.LABEL["cleanup_backlog"], "CLEANUP BACKLOG")
        self.assertIn("(+2 of unknown size)", items(snapshot(state={"auto_cleanup": {"backlog": cases[1][1]}}),
                                                     "cleanup_backlog")[0]["why"])

    def test_arming_with_nothing_to_do_still_tells_the_owner(self):
        self.data = {**self.data, "worktrees": [], "terminals": []}
        self.run_auto()
        snap = snapshot(state=json.loads(hq.STATE_FILE.read_text()))
        self.assertIn("nothing qualifies now", items(snap, "auto_cleanup")[0]["why"])

    def test_the_watcher_survives_a_failing_spawn_and_keeps_the_hourly_gate(self):
        for side, last, calls in ((RuntimeError("fork failed"), 0, 1), (None, NOW - 10 * 60_000, 0), (None, 0, 1)):
            st = json.loads(hq.STATE_FILE.read_text())
            st["auto_cleanup"] = {"last_ms": last}
            hq.STATE_FILE.write_text(json.dumps(st))
            with mock.patch.object(hq, "auto_cleanup_spawn", side_effect=side) as ac, \
                    mock.patch.object(hq, "load_policy", return_value={"auto_cleanup": {"enabled": True}}):
                kind, _ = hq.watch_loop(0, 0, 2, notify_user=False, src=Fixture(FIXTURE), sleep=lambda s: None,
                                        auto_clean=True)
            self.assertIn(kind, ("fresh", "timeout"))  # the poll finished normally
            self.assertEqual(ac.call_count, calls)
            if side:
                self.assertEqual(hq.load_state()["auto_cleanup"]["last_ms"], NOW)  # retried in an hour

    def test_open_pr_closes_only_after_the_worker_reported_done(self):
        st = json.loads(hq.STATE_FILE.read_text())
        st["tasks"].pop("T1")
        st["auto_cleanup"] = {"armed_ms": 0, "drafts": {"t_fin": {"draft": "ls x", "since_ms": NOW - 3 * H}}}
        path = self.ws["finished"]["path"]
        st["pr_cache"] = {path: {"ts": NOW, "branch": "finished", "data": {"number": 5, "state": "OPEN", "url": "u",
                                                                           "statusCheckRollup": []}}}
        hq.STATE_FILE.write_text(json.dumps(st))
        self.assertNotIn("t_fin", {t["handle"] for t in self.run_auto()["closed"]})
        st["auto_cleanup"] = {"armed_ms": 0, "drafts": {"t_fin": {"draft": "ls x", "since_ms": NOW - 3 * H}}}
        hq.STATE_FILE.write_text(json.dumps(st))
        self.data["worktrees"][2]["agents"][0]["lastAssistantMessage"] = "Pushed.\nHQ-RESULT: done — PR #5 in review"
        got = [t for t in self.run_auto()["closed"] if t["handle"] == "t_fin"]
        self.assertIn("worker reported done", got[0]["why"])

    def test_workspaces_go_automatically_only_after_workspace_idle_h(self):
        st = json.loads(hq.STATE_FILE.read_text())
        st["auto_cleanup"] = {"armed_ms": 0}
        hq.STATE_FILE.write_text(json.dumps(st))
        merged = next(w for w in self.data["worktrees"] if w["displayName"] == "merged")
        merged["lastActivityAt"] = NOW - 3 * H  # removable for a manual go (60 min), not for auto (6 h)
        self.assertEqual(self.run_auto()["removed"], [])
        merged["lastActivityAt"] = NOW - 7 * H
        self.assertEqual([r["workspace"] for r in self.run_auto()["removed"]], ["merged"])

    def test_the_watcher_runs_it_at_most_hourly(self):
        self.assertFalse(hq.auto_cleanup_due({}, {}))  # off by default
        self.assertTrue(hq.auto_cleanup_due({}, {"auto_cleanup": {"enabled": True}}))
        self.assertFalse(hq.auto_cleanup_due({"auto_cleanup": {"last_ms": NOW - 30 * 60_000}}, {"auto_cleanup": {"enabled": True}}))
        self.assertTrue(hq.auto_cleanup_due({"auto_cleanup": {"last_ms": NOW - 61 * 60_000}}, {"auto_cleanup": {"enabled": True}}))
        self.assertFalse(hq.auto_cleanup_due({}, {"auto_cleanup": {"enabled": False}}))


class SiblingWorktrees(TempState):
    """worktrees next to a main checkout (~/code/worker-alerts beside worker-svc)."""

    def setUp(self):
        super().setUp()
        hq._clock["now"] = NOW
        self.main = "/Users/<home>/Test/worker-svc"
        self.sib = {"path": "/Users/<home>/Test/worker-alerts", "main": self.main, "repo": "worker-svc",
                    "branch": "chore/alerts-v2", "head": "abc", "quiet_min": 80 * 60}

    def tearDown(self):
        hq._clock["now"] = None
        super().tearDown()

    def assess(self, sib=None, facts=None, state=None, terms=(), policy=None):
        return hq.sibling_assess(sib or self.sib, CleanupTest.facts(None, **(facts or {})), list(terms),
                                 state or {}, policy or {})

    def test_merged_clean_quiet_sibling_is_removable_by_git_without_force(self):
        c = self.assess()
        self.assertEqual((c["tier"], c["removable"]), ("sibling_merged", True), c["blockers"])
        with mock.patch.object(hq, "DRY_RUN", True):
            r = hq.cleanup_apply_one(c, SimpleNamespace(include_idle=False, force_throwaway=False))
        self.assertEqual(r["would_run"], [f"git -C {self.main} worktree remove {self.sib['path']}"])

    def test_blockers(self):
        open_pr = [{"number": 9, "state": "OPEN", "url": "u", "headRefOid": "abc", "author": {"login": "me"}}]
        fu = {"followups": {"4": {"id": 4, "status": "open", "due": "2026-10-30", "text": "look at worker-alerts"}}}
        cases = {"dirty": dict(facts={"dirty": 1}), "open PR": dict(facts={"prs": open_pr}),
                 "fresh": dict(sib={**self.sib, "quiet_min": 5 * 60}), "followup": dict(state=fu),
                 "terminal": dict(terms=[{"worktreePath": self.sib["path"]}]),
                 "keep": dict(policy={"repo": {"worker-svc": {"cleanup_keep": ["worker-alerts"]}}}),
                 "main itself": dict(sib={**self.sib, "path": self.main})}
        for label, kw in cases.items():
            self.assertFalse(self.assess(**kw)["removable"], label)

    def test_git_lists_only_worktrees_next_to_the_main_checkout(self):
        import subprocess
        import tempfile
        root = Path(tempfile.mkdtemp())
        main = root / "repo"
        main.mkdir()
        g = lambda *a, cwd=main: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)  # noqa: E731
        g("init", "-q", "-b", "main")
        g("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "i")
        g("worktree", "add", "-q", "-b", "feat", str(root / "repo-feat"))
        g("worktree", "add", "-q", "-b", "inner", str(main / ".claude" / "worktrees" / "x"))
        hq._clock["now"] = None
        sibs = hq.live_siblings([{"isMainWorktree": True, "path": str(main), "repo": "r"}])
        self.assertEqual([(Path(x["path"]).name, x["branch"]) for x in sibs], [("repo-feat", "feat")])
        self.assertLess(sibs[0]["quiet_min"], 5)


class PushedCleanIdle(unittest.TestCase):
    """A pushed, clean, idle workspace goes even with an open PR: the branch stays on GitHub."""
    ROOT, wt, facts, assess = CleanupTest.ROOT, CleanupTest.wt, CleanupTest.facts, CleanupTest.assess
    setUp, tearDown = CleanupTest.setUp, CleanupTest.tearDown

    def pushed(self, **kw):
        return self.facts(**{"prs": [{"number": 8, "state": "OPEN", "url": "u8", "headRefOid": "abc",
                                      "author": {"login": "me"}}], "upstream_head": "abc",
                             "children_open": [{"number": 9}], **kw})

    def test_pushed_clean_idle_is_removable_with_an_open_pr(self):
        c = self.assess(self.wt("feat", last=NOW - 7 * H), self.pushed())
        self.assertEqual((c["tier"], c["removable"]), ("pushed_clean_idle", True), c["blockers"])
        c = self.assess(self.wt("feat", last=NOW - 7 * H), self.pushed(upstream_head="zzz", in_base=True))
        self.assertEqual(c["tier"], "pushed_clean_idle")

    def test_a_detached_head_on_a_remote_branch_is_removable(self):
        w = {**self.wt("rebase-4332-stack", last=NOW - 7 * H), "branch": ""}
        c = self.assess(w, self.facts(prs=None, upstream_head=None, in_base=False))
        self.assertEqual((c["tier"], c["removable"]), ("pushed_clean_idle", True), c["blockers"])
        self.assertIn("detached", " ".join(c["reasons_ok"]))
        self.assertIsNone(self.assess(w, self.facts(prs=None, upstream_head=None, unpushed=2))["tier"])
        self.assertFalse(self.assess(w, self.facts(prs=None, upstream_head=None, dirty=1))["removable"])

    def test_head_at_the_tip_of_a_tracked_remote_branch_of_another_name(self):
        f = self.pushed(upstream_head=None, in_base=False, tracking_head="abc")
        c = self.assess(self.wt("feat", last=NOW - 7 * H), f)
        self.assertEqual((c["tier"], c["removable"]), ("pushed_clean_idle", True), c["blockers"])
        self.assertIn("tip of its tracked remote branch", " ".join(c["reasons_ok"]))
        self.assertIsNone(self.assess(self.wt("feat", last=NOW - 7 * H),
                                      self.pushed(upstream_head=None, tracking_head="zzz"))["tier"])
        self.assertTrue(self.assess(self.wt("feat", last=NOW - 7 * H), {**f, "upstream_ahead": True})["upstream_ahead"])

    def test_facts_from_real_git_tracking_a_remote_and_a_local_upstream(self):
        """tracking_head comes only from an upstream under refs/remotes/; upstream_ahead when it has commits HEAD
        lacks. A branch that tracks a local branch, with commits on no remote, never looks pushed."""
        import shutil
        import subprocess
        import tempfile
        if not shutil.which("git"):
            self.skipTest("no git")
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "test@localhost",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "test@localhost"}

        def git(*a, cwd=None):
            return subprocess.run(["git", *a], cwd=cwd, env=env, check=True, capture_output=True,
                                  text=True).stdout.strip()
        git("init", "-q", "--bare", "-b", "main", str(tmp / "origin.git"))
        git("clone", "-q", str(tmp / "origin.git"), str(tmp / "wt"))
        wt = str(tmp / "wt")
        git("checkout", "-q", "-b", "main", cwd=wt)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=wt)
        git("push", "-q", "-u", "origin", "main", cwd=wt)
        git("checkout", "-q", "-b", "api/feat", cwd=wt)
        git("commit", "-q", "--allow-empty", "-m", "work", cwd=wt)
        git("push", "-q", "-u", "origin", "api/feat:ci/other", cwd=wt)

        def facts(branch):
            with mock.patch.object(hq, "_gh_prs", return_value=[]), \
                    mock.patch.dict(os.environ, {k: env[k] for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")}):
                return hq.live_cleanup_facts(wt, branch, "web-app")
        f = facts("api/feat")
        self.assertEqual((f["tracking_head"], f["upstream_head"], f["upstream_ahead"], f["unpushed"]),
                         (f["head"], None, False, 0))
        git("clone", "-q", "-b", "ci/other", str(tmp / "origin.git"), str(tmp / "other"))  # pushed from elsewhere
        git("commit", "-q", "--allow-empty", "-m", "theirs", cwd=str(tmp / "other"))
        git("push", "-q", "origin", "ci/other", cwd=str(tmp / "other"))
        git("fetch", "-q", "origin", cwd=wt)
        f = facts("api/feat")
        self.assertNotEqual(f["tracking_head"], f["head"])
        self.assertTrue(f["upstream_ahead"])
        git("checkout", "-q", "-b", "loc", "--track", "main", cwd=wt)  # upstream = the local main
        git("commit", "-q", "--allow-empty", "-m", "local only", cwd=wt)
        f = facts("loc")
        self.assertEqual((f["tracking_head"], f["unpushed"]), (None, 1))
        c = self.assess(self.wt("loc", branch="loc", last=NOW - 7 * H), {**self.facts(prs=[]), **f})
        self.assertNotEqual(c["tier"], "pushed_clean_idle")
        self.assertFalse(c["removable"])

    def test_not_idle_enough_dirty_unpushed_or_mentioned_stays(self):
        self.assertIsNone(self.assess(self.wt("feat", last=NOW - 5 * H), self.pushed())["tier"])
        self.assertFalse(self.assess(self.wt("feat", last=NOW - 7 * H), self.pushed(dirty=2))["removable"])
        self.assertIsNone(self.assess(self.wt("feat", last=NOW - 7 * H), self.pushed(upstream_head="zzz"))["tier"])
        fu = {"followups": {"3": {"id": 3, "status": "open", "due": "2026-10-30", "text": "check api/feat later"}}}
        c = self.assess(self.wt("feat", last=NOW - 7 * H), self.pushed(), state=fu)
        self.assertFalse(c["removable"])
        self.assertIn("F3", " ".join(c["blockers"]))
        c = self.assess(self.wt("feat", last=NOW - 7 * H), self.pushed(), policy={"auto_cleanup": {"workspace_idle_h": 8}})
        self.assertIsNone(c["tier"])

    def test_a_workspace_on_a_base_branch_is_never_this_tier(self):
        for br in ("main", "hotfix", "master"):
            self.assertIsNone(self.assess(self.wt("feat", branch=br, last=NOW - 7 * H), self.pushed())["tier"])


def io_capture(fn) -> str:
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn()
    return buf.getvalue()


class OwnerAsksTest(TempState):
    """«Waiting for you»: `asks`, the HQ home card in `mirror`, `Closed:` on close."""

    HOME_WID = "repo1::/tmp/hq-home"

    def setUp(self):
        super().setUp()
        hq._clock["now"] = NOW
        self.home = self.tmp / "openhq"
        self.home.mkdir()
        self.patches.append(mock.patch.object(hq, "HQ_HOME", self.home))
        self.patches[-1].start()

    def open(self, entries):
        with mock.patch("sys.stdin", io.StringIO(json.dumps(entries))):
            return json.loads(io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="open"))))

    def close(self, n, outcome="done", note=None):
        quote = "go" if outcome == "done" else None  # done needs the owner's words, the rest a reason
        note = note if note or outcome == "done" else "test: why"
        with mock.patch("sys.stderr", io.StringIO()):  # the no-hold reminder
            return io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="close", id=n, outcome=outcome, note=note,
                                                                      owner_quote=quote)))

    def asks(self, fmt="text", changed=False):
        return io_capture(lambda: hq.cmd_asks(SimpleNamespace(format=fmt, changed=changed)))

    def mirror(self, comment=None, attention=(), dry=False, extra_ws=()):
        snap = {"attention": list(attention), "errors": [], "_updates": {"pr_cache": {}, "baseline_ms": 1},
                "workspaces": [{"worktree_id": self.HOME_WID, "path": str(self.home), "comment": comment},
                               *extra_ws]}
        calls = []
        with mock.patch.object(hq, "collect", return_value=snap), \
                mock.patch.object(hq, "run", side_effect=lambda cmd, **kw: (calls.append(cmd), (0, "", ""))[1]), \
                mock.patch.object(hq, "DRY_RUN", False):
            out = json.loads(io_capture(lambda: hq.cmd_mirror(SimpleNamespace(dry_run=dry))))
        return out, calls

    def test_asks_lists_every_open_decision_with_its_kind_oldest_first(self):
        self.assertEqual(self.asks(), "Nothing is waiting for you.\n")
        self.open([{"summary": "merge #4567?", "proposal": "run flow-pr-merge"},
                   {"summary": "Do: bot token", "proposal": "save in ~/.config/x"},
                   {"summary": "log in to claude", "proposal": "claude /login", "kind": "do"},
                   {"summary": "line one\nline two", "proposal": "p"}])
        self.close(4, "declined")
        self.assertEqual(self.asks().splitlines(), [
            "## Waiting for you (3)",
            "### Blocks work (3)",  # grouped by urgency; none set: all inferred "blocks"
            "**1** · decide · merge #4567? → run flow-pr-merge",
            "**2** · do · bot token → save in ~/.config/x",
            "**3** · do · log in to claude → claude /login"])
        rows = json.loads(self.asks("json"))
        self.assertEqual([(r["id"], r["kind"]) for r in rows], [(1, "decide"), (2, "do"), (3, "do")])
        self.assertEqual(hq.asks_rows({"decisions": {"9": {"id": 9, "status": "open", "summary": "a\nb",
                                                            "proposal": "c"}}})[0]["summary"], "a b")
        with self.assertRaises(SystemExit):
            self.open([{"summary": "x", "proposal": "y", "kind": "maybe"}])

    def test_asks_tasks_prints_task_status_only_from_this_turns_snapshot(self):
        """`asks --tasks`: status lines come from a snapshot taken after the last HQ turn ended; an older one gives a
        line asking for a snapshot, never the stored statuses. A result a poll saw but HQ has not acked is finished,
        never running (long-finished tasks were once reported as still working)."""
        now = hq.now_ms()
        with hq.locked_state() as st:
            st["tasks"] = {"T1": {"id": "T1", "title": "Fix lint", "status": "running", "created_ms": now - 600_000},
                           "T2": {"id": "T2", "title": "Audit", "status": "reported", "result": "HQ-RESULT: done - ok"},
                           "T3": {"id": "T3", "title": "Old", "status": "done"},
                           "T4": {"id": "T4", "title": "Probe", "status": "running", "created_ms": now - 500_000,
                                  "result": "HQ-RESULT: done - probed", "result_ms": now - 30_000}}
            st["hq_context"] = {"ms": now - 60_000}
            st["last_snapshot_id"] = str(now - 120_000)  # before the last turn ended
        tasks = lambda: io_capture(lambda: hq.cmd_asks(SimpleNamespace(format="text", tasks=True))).splitlines()
        self.assertEqual(self.asks(), "Nothing is waiting for you.\n")  # plain asks: unchanged, safe to paste
        out = tasks()
        self.assertEqual(out[0], "Nothing is waiting for you.")
        self.assertTrue(out[2].startswith("## Tasks: the last snapshot"), out)
        self.assertIn("run `hq.py snapshot` first", out[3])
        self.assertFalse(any(l.startswith("- T") for l in out))
        with hq.locked_state() as st:
            st["last_snapshot_id"] = str(now - 10_000)  # this turn
        out = tasks()
        self.assertTrue(out[2].startswith("## Tasks (snapshot "), out)  # a heading ends the 'Waiting for you' block
        self.assertTrue(out[3].startswith("- T2 done, result not closed · Audit: HQ-RESULT: done - ok"), out)
        self.assertTrue(out[4].startswith("- T1 running since ") and out[4].endswith("· Fix lint"), out)
        self.assertTrue(out[5].startswith("- T4 finished, result not read yet · Probe"), out)
        self.assertEqual(len(out), 6)  # done tasks are not listed
        self.assertEqual(json.loads(self.asks("json")), [])  # json stays the decision rows

    # ---- urgency groups in the 'Waiting for you' block
    def update(self, n, **kw):
        a = {"op": "update", "id": n, "urgency": None, "urgent_why": None, "due": None, "summary": None,
             "proposal": None, **kw}
        return json.loads(io_capture(lambda: hq.cmd_decision(SimpleNamespace(**a))))

    def main(self, *argv, stdin=""):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(sys, "argv", ["hq.py", *argv]), mock.patch("sys.stdin", io.StringIO(stdin)):
            try:
                hq.main()
                return 0, out.getvalue()
            except SystemExit as e:
                return e.code, out.getvalue()

    def test_open_infers_the_class_and_says_why(self):
        out = self.open([{"summary": "merge #12?", "proposal": "merge it"},
                         {"summary": "audit ready", "proposal": "read the report ~/x.md, then say read", "kind": "do"},
                         {"summary": "audit", "proposal": "read the report", "kind": "decide"}])  # a choice, not a read
        self.assertEqual([o["urgency"] for o in out], ["blocks", "read", "blocks"])
        self.assertTrue(all(o["urgency_inferred"] for o in out))
        with hq.locked_state() as st:  # nothing stored: inferred at read time
            self.assertNotIn("urgency", st["decisions"]["1"])
        rows = {r["id"]: r for r in json.loads(self.asks("json"))}
        self.assertEqual((rows[2]["urgency"], rows[2]["urgency_source"]), ("read", "inferred"))
        self.assertEqual(hq.urgency_infer({"summary": "do: x", "proposal": "Read the status"})[0], "read")
        self.assertEqual(hq.urgency_infer({"summary": "do: x", "proposal": "read report"})[0], "read")

    def test_urgent_needs_its_line_and_prints_it_on_the_ask_line(self):
        with mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as e:
                self.open([{"summary": "meeting", "proposal": "answer", "urgency": "urgent"}])
            self.assertIn("urgent-why", str(e.exception))
            for bad in ({"urgency": "later", "urgent_why": "x"},  # the line is for urgent only
                        {"urgency": "soon"}, {"urgency": "urgent", "urgent_why": "waits on **12**"},
                        {"urgency": "urgent", "urgent_why": "x", "due": "24.11"},
                        {"urgency": "urgent", "urgent_why": "x" * (hq.URGENT_WHY_MAX + 1)}):
                with self.assertRaises(SystemExit):
                    self.open([{"summary": "a", "proposal": "b", **bad}])
        self.assertEqual(json.loads(self.asks("json")), [])  # refusals wrote nothing
        out = self.open([{"summary": "meeting", "proposal": "answer", "urgency": "urgent",
                          "urgent_why": "meeting\nTue 12:00", "due": "2026-11-24 12:00"}])
        self.assertEqual(out[0], {"id": 1, "urgency": "urgent", "urgency_why": "meeting Tue 12:00",
                                  "urgency_due": "2026-11-24 12:00"})
        self.assertEqual(self.asks().splitlines()[1:], ["### Urgent: a deadline or someone waiting (1)",
                                                        "**1** · decide · meeting → answer · ⏰ meeting Tue 12:00"])
        # update: the class changes; urgent without a line refused; --due alone keeps the line
        self.open([{"summary": "b", "proposal": "c"}])
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            self.update(2, urgency="urgent")
        self.assertEqual(self.update(1, due="2026-11-25")["urgency_why"], "meeting Tue 12:00")
        self.assertEqual(self.update(1, due="2026-11-25T09:00")["urgency_due"], "2026-11-25 09:00")  # one stored form
        self.assertEqual(self.update(2, urgency="urgent", urgent_why="the reviewer waits")["urgency"], "urgent")
        self.assertEqual(self.update(1, urgency="read"), {"id": 1, "urgency": "read", "asks_line": "changed",
                                                          "asks_line_now": "**1** · decide · meeting → answer"})
        with hq.locked_state() as st:
            self.assertEqual({k for k in st["decisions"]["1"] if k.startswith("urgency")}, {"urgency"})
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):  # nothing to change
            self.update(2)
        # re-opening the same key keeps the class unless a new one is given
        self.open([{"key": "k", "summary": "x", "proposal": "y", "urgency": "later"}])
        self.assertEqual(self.open([{"key": "k", "summary": "x2", "proposal": "y"}])[0]["urgency"], "later")

    def test_asks_groups_in_order_by_deadline_then_number(self):
        self.open([{"summary": f"d{i}", "proposal": "p"} for i in range(1, 8)])
        self.update(2, urgency="read")
        self.update(3, urgency="urgent", urgent_why="someone waits")
        self.update(4, urgency="urgent", urgent_why="call on the 25th", due="2026-11-25")
        self.update(5, urgency="urgent", urgent_why="call on the 24th", due="2026-11-24 12:00")
        self.update(6, urgency="later")
        text = self.asks().rstrip("\n")
        self.assertEqual([l.split(" · ")[0] for l in text.splitlines()], [
            "## Waiting for you (7)", "### Urgent: a deadline or someone waiting (3)", "**5**", "**4**", "**3**",
            "### Blocks work (2)", "**1**", "**7**", "### Can wait (1)", "**6**", "### To read (1)", "**2**"])
        self.assertEqual([r["id"] for r in json.loads(self.asks("json"))], [5, 4, 3, 1, 7, 6, 2])

    def test_update_and_open_take_the_urgency_flags_through_main(self):
        self.open([{"summary": "a", "proposal": "b"}, {"summary": "c", "proposal": "d"}])
        code, out = self.main("decision", "update", "--id", "2", "--urgency", "later")
        self.assertEqual((code, out.splitlines()[0]), (0, "decision 2 updated"))
        self.assertEqual(hq.load_state()["decisions"]["2"]["urgency"], "later")
        self.assertNotEqual(self.main("decision", "update", "--id", "2")[0], 0)  # nothing to change
        js = json.dumps([{"summary": "prepare the call", "proposal": "read the notes", "kind": "do"}])
        base = ["decision", "open", "--urgency", "urgent"]
        self.assertNotEqual(self.main(*base, stdin=js)[0], 0)  # urgent without its line
        code, out = self.main(*base, "--urgent-why", "call Tue 12:00", "--due", "2026-11-24 12:00", "--json", stdin=js)
        got = json.loads(out)[0]
        self.assertEqual((code, got["urgency"], got["urgency_why"], got["urgency_due"]),
                         (0, "urgent", "call Tue 12:00", "2026-11-24 12:00"))
        code, out = self.main("decision", "open", "--json", stdin=js)  # no flag: inferred read, said why
        self.assertEqual(json.loads(out)[0]["urgency"], "read")

    def test_update_summary_changes_the_asks_line_and_says_so(self):
        self.open([{"summary": "Renew the TLS certificate: 30 days left", "proposal": "Renew for 1 year"}])
        out = self.update(1, summary="Renew the TLS certificate: 2 days left", urgency="urgent",
                          urgent_why="expires on Friday")
        self.assertEqual(out["asks_line"], "changed")
        line = self.asks()
        self.assertIn("**1** · decide · Renew the TLS certificate: 2 days left → Renew for 1 year", line)
        self.assertNotIn("30 days left", line)
        self.assertEqual(out["asks_line_now"], hq.ask_line(hq.asks_rows(hq.load_state())[0]))
        self.assertEqual(self.update(1, proposal="Renew for 2 years")["asks_line"], "changed")
        self.assertIn("→ Renew for 2 years", self.asks())
        same = self.update(1, due="2026-11-30")  # the deadline is not on the line
        self.assertTrue(same["asks_line"].startswith("unchanged: `hq.py asks` renders summary → proposal"))
        self.assertIn("hq.py decision update --id 1 --summary", same["asks_line"])
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            self.update(1, summary="   ")
        self.assertEqual(hq.load_state()["decisions"]["1"]["proposal"], "Renew for 2 years")

    def test_open_names_the_new_ids_first_and_last_and_hints_after(self):
        js = json.dumps([{"summary": "Read the audit", "proposal": "Answer", "urgency": "later"},
                         {"summary": "Read the probe", "proposal": "Answer", "urgency": "later"}])
        grant = [{"id": "n1", "kind": "rule", "quote": "send me every report I ask for", "score": 3}]
        with mock.patch.object(hq, "covering_grants", return_value=grant), \
                mock.patch.object(hq, "covering_grant_lines", return_value=["possible covering grant: n1 (rule)"]):
            code, short = self.main("decision", "open", stdin=js)
        lines = short.splitlines()
        self.assertEqual(code, 0)
        self.assertEqual(lines[:2], ["decision 1 open · later", "decision 2 open · later"])
        self.assertEqual(lines[2], "hints for decision 1 (it WAS created, open; nothing here is a refusal):")
        self.assertIn("hints for decision 2 (it WAS created, open; nothing here is a refusal):", lines)
        self.assertTrue(lines[-1].startswith("created: decision 1, 2 (open;"), lines[-1])
        self.assertEqual(sorted(hq.load_state()["decisions"]), ["1", "2"])

    def test_reopening_the_same_key_can_set_its_kind(self):
        self.open([{"key": "k:1", "summary": "a", "proposal": "b"}])
        self.assertEqual(self.open([{"key": "k:1", "summary": "a", "proposal": "b", "kind": "do"}])[0]["reused"], True)
        self.assertEqual(json.loads(self.asks("json"))[0]["kind"], "do")

    def test_close_prints_a_closed_line_with_the_note_or_the_outcome(self):
        self.open([{"summary": "a", "proposal": "b"}, {"summary": "c", "proposal": "d"}])
        out = self.close(1, "done", "owner said go").splitlines()
        self.assertEqual(out[0], "Closed: 1 — owner said go")
        self.assertEqual(json.loads(out[1])["status"], "done")
        self.assertEqual(self.close(2, "obsolete", "already merged").splitlines()[0], "Closed: 2 — already merged")

    def test_mirror_writes_the_list_on_the_hq_home_card_and_dots_only_new_numbers(self):
        out, calls = self.mirror()  # empty: the prefixed sentinel, so the next mirror may overwrite it
        self.assertEqual(calls, [[hq.ORCA, "worktree", "set", "--worktree", f"id:{self.HOME_WID}", "--json",
                                  "--comment", "HQ: Nothing is waiting for you"]])
        self.open([{"summary": "merge #4567?", "proposal": "run flow-pr-merge"},
                   {"summary": "x" * 200, "proposal": "y", "kind": "do"}])
        out, calls = self.mirror(comment="HQ: Nothing is waiting for you")
        text = calls[0][calls[0].index("--comment") + 1]
        self.assertEqual(text.splitlines()[:2], ["HQ: Waiting for you (2)", "1 · decide · merge #4567?"])
        self.assertTrue(all(len(l) <= 80 for l in text.splitlines()))
        self.assertEqual(calls[0][-1], "--unread")
        out, calls = self.mirror(comment=text)  # unchanged and no new number: nothing to do
        self.assertEqual((out, calls), ([], []))
        self.close(1)
        out, calls = self.mirror(comment=text)  # a closed one: rewrite, no dot
        self.assertNotIn("--unread", calls[0])
        self.assertTrue(calls[0][-1].startswith("HQ: Waiting for you (1)\n2 · do · xxx"))

    def test_mirror_caps_the_card_and_never_overwrites_someone_elses_comment(self):
        self.open([{"summary": f"d{i}", "proposal": "p"} for i in range(15)])
        out, calls = self.mirror()
        lines = calls[0][calls[0].index("--comment") + 1].splitlines()
        self.assertEqual((len(lines), lines[-1]), (14, "+3 more"))
        self.open([{"summary": "new", "proposal": "p"}])
        out, calls = self.mirror(comment="owner: my own note")
        self.assertEqual(calls, [[hq.ORCA, "worktree", "set", "--worktree", f"id:{self.HOME_WID}", "--json",
                                  "--unread"]])  # the dot only, the comment stays

    def test_mirror_keeps_item_comments_off_the_home_card_and_dry_run_keeps_state(self):
        it = {"worktree_id": self.HOME_WID, "workspace": "openhq", "kind": "forgotten", "priority": 2,
              "key": "forgotten:home", "why": "asleep with 2 uncommitted files"}
        with hq.locked_state() as st:
            st["mirrored"] = {self.HOME_WID: "forgotten:old"}  # an older per-item comment on the home card
        out, calls = self.mirror(comment="HQ: Nothing is waiting for you", attention=[it])
        self.assertEqual(calls, [])  # no item comment, no clearing of the list
        self.assertNotIn(self.HOME_WID, hq.load_state()["mirrored"])
        self.open([{"summary": "a", "proposal": "b"}])
        out, calls = self.mirror(comment="HQ: Nothing is waiting for you", dry=True)
        self.assertEqual((out[0]["result"], calls), ("dry-run", []))
        self.assertEqual(hq.load_state()["asks_card"]["ids"], [])  # the dry run recorded nothing
        out, calls = self.mirror(comment="HQ: Nothing is waiting for you")
        self.assertEqual(hq.load_state()["asks_card"]["ids"], [1])

    def test_a_vanished_item_marks_its_decision_maybe_resolved_until_it_comes_back(self):
        self.open([{"key": "ci_failed:w:#1@a", "summary": "CI red", "proposal": "fix"},
                   {"summary": "keyless", "proposal": "p"}])
        with hq.locked_state() as st:
            hq.annotate_decisions(st, {"attention": [], "errors": ["gh: rate limit"]})  # partial: no verdict
        self.assertNotIn("stale_ms", hq.load_state()["decisions"]["1"])
        with hq.locked_state() as st:
            hq.annotate_decisions(st, {"attention": [], "errors": []})
        # no "maybe resolved" label in front of the user; the decision stays marked for HQ's snapshot line
        self.assertEqual(self.asks().splitlines()[2:], ["**1** · decide · CI red → fix", "**2** · decide · keyless → p"])
        self.assertTrue(hq.asks_card_text(hq.asks_rows(hq.load_state())).splitlines()[1].startswith("1 · decide"))
        self.assertTrue(hq.load_state()["decisions"]["1"].get("stale_ms"))
        with hq.locked_state() as st:
            hq.annotate_decisions(st, {"attention": [{"key": "ci_failed:w:#1@a"}], "errors": []})
        self.assertEqual(self.asks().splitlines()[2], "**1** · decide · CI red → fix")

    def test_explicit_kind_wins_over_the_prefix_and_a_bad_kind_writes_nothing(self):
        self.open([{"summary": "Do: choose A or B", "proposal": "p", "kind": "decide"}])
        self.assertEqual(self.asks().splitlines()[2], "**1** · decide · choose A or B → p")  # [1]: group head
        with self.assertRaises(SystemExit):
            self.open([{"summary": "ok", "proposal": "p"}, {"summary": "x", "proposal": "y", "kind": "maybe"}])
        self.assertEqual(len(hq.load_state()["decisions"]), 1)
        self.assertNotIn("ok", hq.ACTIONS_LOG.read_text())

    def test_a_failed_card_write_keeps_the_dot_pending(self):
        self.open([{"summary": "a", "proposal": "b"}])
        snap = {"attention": [], "errors": [], "_updates": {"pr_cache": {}, "baseline_ms": 1},
                "workspaces": [{"worktree_id": self.HOME_WID, "path": str(self.home), "comment": None}]}
        with mock.patch.object(hq, "collect", return_value=snap), \
                mock.patch.object(hq, "run", return_value=(1, "", "busy")), mock.patch.object(hq, "DRY_RUN", False):
            out = json.loads(io_capture(lambda: hq.cmd_mirror(SimpleNamespace(dry_run=False))))
        self.assertEqual(out[0]["result"], "failed")
        self.assertNotIn("asks_card", hq.load_state())
        out, calls = self.mirror()
        self.assertEqual(calls[0][-1], "--unread")

    def test_recall_lists_every_open_decision_with_its_kind(self):
        self.open([{"summary": f"d{i}", "proposal": "p"} for i in range(12)] +
                  [{"summary": "token", "proposal": "p", "kind": "do"}])
        rec = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True)))
        self.assertIn("## Open decisions (13;", rec)
        self.assertIn("- 1 · decide · d0 → p", rec)
        self.assertIn("- 13 · do · token → p", rec)

    def test_mirror_clears_orphan_hq_comments_only(self):
        """An HQ line on a card that `mirrored` no longer tracks is cleared; a comment someone else wrote stays."""
        home = hq.asks_card_text([])
        ws = [{"worktree_id": "w1::/a", "path": "/a", "comment": "HQ: task not met: T50 is blocked"},
              {"worktree_id": "w2::/b", "path": "/b", "comment": "owner: HQ: my own note"},
              {"worktree_id": "w3::/c", "path": "/c", "comment": None}]
        out, calls = self.mirror(comment=home, extra_ws=ws)
        self.assertEqual(calls, [[hq.ORCA, "worktree", "set", "--worktree", "id:w1::/a", "--json", "--comment", ""]])
        self.assertEqual(hq.load_state()["mirrored"], {})
        out, calls = self.mirror(comment=home, extra_ws=[{**ws[0], "comment": ""}, *ws[1:]])
        self.assertEqual(calls, [])  # cleared: nothing more to do
        with mock.patch.object(hq, "collect", return_value={"attention": [], "errors": ["screen t1: timeout"],
                                                            "_updates": {"pr_cache": {}, "baseline_ms": 1},
                                                            "workspaces": ws}), \
                mock.patch.object(hq, "run", return_value=(0, "", "")), mock.patch.object(hq, "DRY_RUN", False):
            out = json.loads(io_capture(lambda: hq.cmd_mirror(SimpleNamespace(dry_run=False))))
        self.assertEqual([a["worktree_id"] for a in out], ["w1::/a"])  # a screen read error still sweeps

    def test_mirror_keeps_orphans_on_a_partial_snapshot_and_retries_a_failed_clear(self):
        home = hq.asks_card_text([])
        snap = {"attention": [], "errors": ["gh: rate limit"], "_updates": {"pr_cache": {}, "baseline_ms": 1},
                "workspaces": [{"worktree_id": self.HOME_WID, "path": str(self.home), "comment": home},
                               {"worktree_id": "w1::/a", "path": "/a", "comment": "HQ: conflicts: PR #1"},
                               {"worktree_id": "w2::/b", "path": "/b", "comment": "HQ: needs input"}]}
        with hq.locked_state() as st:
            st["mirrored"] = {"w2::/b": "needs_input:w2"}  # tracked: cleared as before, even on a partial snapshot
        with mock.patch.object(hq, "collect", return_value=snap), \
                mock.patch.object(hq, "run", return_value=(1, "", "busy")), mock.patch.object(hq, "DRY_RUN", False):
            out = json.loads(io_capture(lambda: hq.cmd_mirror(SimpleNamespace(dry_run=False))))
        self.assertEqual([(a["worktree_id"], a["result"]) for a in out], [("w2::/b", "failed")])  # w1: no sweep
        self.assertEqual(hq.load_state()["mirrored"], {"w2::/b": "needs_input:w2"})  # kept for the retry
        out, calls = self.mirror(comment=home, extra_ws=snap["workspaces"][1:])
        self.assertEqual(sorted(c[4] for c in calls), ["id:w1::/a", "id:w2::/b"])
        self.assertEqual(hq.load_state()["mirrored"], {})

    def test_mirror_without_the_home_card_skips_the_list(self):
        self.open([{"summary": "a", "proposal": "b"}])
        snap = {"attention": [], "errors": [], "_updates": {"pr_cache": {}, "baseline_ms": 1},
                "workspaces": [{"worktree_id": "other::/x", "path": "/x", "comment": None}]}
        with mock.patch.object(hq, "collect", return_value=snap), mock.patch.object(hq, "run") as run:
            self.assertEqual(json.loads(io_capture(lambda: hq.cmd_mirror(SimpleNamespace(dry_run=False)))), [])
        run.assert_not_called()


def _tr_line(typ, content, **kw):
    return json.dumps({"type": typ, "message": {"role": typ, "content": content, **kw.pop("msg", {})}, **kw})


GH_ON = {"adapters": {"github": True}}  # a full poll records task verdicts


class Resume(TempState):
    """`hq.py resume --task T` / `--lost` after an Orca restart left agents running outside any pane."""

    WPATH = "/h/orca/workspaces/web-app/probe"
    SID = "abc-123"

    def setUp(self):
        super().setUp()
        self.proj = self.tmp / "projects" / "-h-orca-workspaces-web-app-probe"
        self.proj.mkdir(parents=True)
        self.kills, self.created, self.sent = [], [], []
        self.terms = [{"handle": "term_hq"}]
        self.view = {"procs": [], "panes_ok": True, "problem": None}
        self.lean = str(self.tmp / "lean.json")
        Path(self.lean).write_text("{}")
        self.GUARD = f"--dangerously-skip-permissions --settings {self.lean}"
        pol = self.tmp / "policy.toml"
        pol.write_text('[default]\nautonomy = "full"\n\n[models]\nagent = "opus"\n')

        def no_kill(pid, sig):  # every test must say which pid it allows: a real signal never leaves a test
            raise AssertionError(f"os.kill({pid}, {sig}) not allowed here")
        self.kill = no_kill

        def fake_orca(args, timeout=30):
            if args[:2] == ["terminal", "create"]:
                self.created.append(args)
                return {"terminal": {"handle": "term_new"}}
            if args[:2] == ["terminal", "wait"]:
                return {"satisfied": True}
            raise AssertionError(args)
        live = SimpleNamespace(worktrees=lambda: [{"worktreeId": "wt7", "path": self.WPATH}],
                               terminals=lambda: self.terms)
        for p in (mock.patch.object(hq, "CLAUDE_PROJECTS", self.tmp / "projects"),
                  mock.patch.object(hq, "LiveSource", lambda: live),
                  mock.patch.object(hq, "claude_proc_view", lambda *a, **k: copy.deepcopy(self.view)),
                  mock.patch.object(hq.os, "kill", lambda pid, sig: self.kill(pid, sig)),
                  mock.patch.object(hq, "orca_json", fake_orca),
                  mock.patch.object(hq, "accept_folder_trust", lambda *a, **k: None),
                  mock.patch.object(hq, "git_half_done", lambda p: []),
                  mock.patch.object(hq, "do_send", lambda ns: (self.sent.append(ns) or (0, {"ok": True}))),
                  mock.patch.object(hq, "timeline", lambda *a, **k: None),
                  mock.patch.object(hq, "RESUME_STOP_WAIT_S", 1),
                  mock.patch.object(hq, "POLICY_FILE", pol)):
            p.start()
            self.patches.append(p)

    def transcript(self, name=None, first="[from OpenHQ] Task T7: read ~/b/T7.md and do it.", tail=(), age_s=3600):
        f = self.proj / f"{name or self.SID}.jsonl"
        f.write_text("\n".join([_tr_line("user", first), *tail]) + "\n")
        os.utime(f, (time.time() - age_s, time.time() - age_s))
        return f

    IDLE = (_tr_line("assistant", [{"type": "text", "text": "Working on it."}], msg={"stop_reason": "end_turn"}),
            json.dumps({"type": "system", "subtype": "turn_duration"}))
    MID = (_tr_line("assistant", [{"type": "tool_use", "id": "x", "name": "Bash", "input": {}}],
                    msg={"stop_reason": "tool_use"}),)

    def task(self, **kw):
        t = {"id": "T7", "title": "probe", "status": "running", "handle": "term_old",
             "worktree_id": "wt7", "model_flag": None, "repo": "web-app", "created_ms": 1,
             "guard": self.GUARD, "lost_seen_ms": 5, **kw}
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T7": t}}))

    def proc(self, pid, session=SID, cwd=WPATH, pane=None, status="idle", verified=True):
        return {"pid": pid, "ppid": 1, "age_s": 7200, "argv": "claude --model x", "cwd": cwd, "cwd_from": "lsof",
                "session": session if verified else None, "session_file": session, "status": status,
                "kind": "interactive", "verified": verified, "pane": pane}

    def run_cmd(self, **kw):
        buf = io.StringIO()
        a = SimpleNamespace(task="T7", lost=False, dry_run=False, no_send=False, text=None, stop_orphan=False,
                            force=False, user_asked=False, owner_quote=None)
        for k, v in kw.items():
            setattr(a, k, v)
        code = 0
        with contextlib.redirect_stdout(buf):
            try:
                hq.cmd_resume(a)
            except SystemExit as e:
                code = e.code
        out = buf.getvalue()
        return code, (json.loads(out) if out.strip().startswith("{") else out)

    def handle(self):
        return json.loads(hq.STATE_FILE.read_text())["tasks"]["T7"]

    def test_transcript_choice_by_first_user_line(self):
        ok = self.transcript("good", tail=self.IDLE, age_s=500)
        self.transcript("prefix", first="[from OpenHQ] Task T70: read it.", age_s=10)  # T7 is a prefix of T70
        self.transcript("quoted", first="hello", tail=(_tr_line("user", "[from OpenHQ] Task T7: x"),), age_s=20)
        meta = self.proj / "meta.jsonl"  # the brief pointer after system-reminder blocks counts; isMeta does not
        meta.write_text("\n".join([_tr_line("user", "[from OpenHQ] Task T7: fake", isMeta=True),
                                   _tr_line("user", [{"type": "text", "text": "<system-reminder>x</system-reminder>"},
                                                     {"type": "text", "text": "\n[from OpenHQ] Task T7: real"}])]))
        os.utime(meta, (time.time() - 1000, time.time() - 1000))
        self.assertEqual(hq.task_transcript_strict(self.WPATH, "T7"), ok)
        self.assertEqual(hq.task_transcript(self.WPATH, "T7").stem, "prefix")  # the loose matcher picks the wrong one
        ok.unlink()
        self.assertEqual(hq.task_transcript_strict(self.WPATH, "T7"), meta)

    def test_tail_state_mid_turn_idle_and_result(self):
        f = self.transcript(tail=self.MID)
        st = hq.transcript_tail_state(f)
        self.assertTrue(st["mid_turn"])
        self.assertIsNone(st["result"])
        f = self.transcript(first="[from OpenHQ] Task T7: end with `HQ-RESULT: done — <outcome>`", tail=self.IDLE)
        st = hq.transcript_tail_state(f)
        self.assertEqual((st["mid_turn"], st["result"]), (False, None))  # the brief's template is no result
        f = self.transcript(tail=(_tr_line("assistant", [{"type": "text", "text": "Done.\nNEXT: none — x\n"
                                                          "HQ-RESULT: blocked — need a key"}],
                                           msg={"stop_reason": "end_turn"}, timestamp="2026-11-23T20:00:00Z"),))
        st = hq.transcript_tail_state(f)
        self.assertEqual(st["result"][0], "HQ-RESULT: blocked — need a key")
        self.assertFalse(st["mid_turn"])
        f = self.transcript(tail=self.IDLE, age_s=30)  # written 30 s ago: maybe still in its turn
        self.assertTrue(hq.transcript_tail_state(f)["mid_turn"])

    def test_proc_view_maps_panes_sessions_and_pid_reuse(self):
        now = time.time()
        ps = "\n".join(["  1     0   99-00:00:00 /sbin/launchd",
                        "900     1   3-00:00:00 /x/Orca Agents.app/Contents/MacOS/Orca Agents",
                        "901   900   02:00:00 login -pf x", "902   901   02:00:00 -zsh",
                        "903   902   02:00:00 claude --plugin-dir /x --model opus[1m]",
                        "800     1   01:00:00 /Applications/Orca.app/Contents/MacOS/Orca",
                        "801   800   30:00 login -pf x", "802   801   30:00 -zsh",
                        "803   802   30:00 claude --resume s2 --model opus[1m]",
                        "904   902   01:00 claude --model x", "905   902   01:00 node claude-helper"])
        lsof = "p903\nfcwd\nn/w/a\np803\nfcwd\nn/w/b\np904\nfcwd\nn/w/a\n"
        runner = lambda cmd, timeout=10: (0, ps, "") if cmd[0] == "ps" else (0, lsof, "")
        sd = self.tmp / "sess"
        sd.mkdir()
        (sd / "903.json").write_text(json.dumps({"pid": 903, "sessionId": "s1", "cwd": "/w/a", "status": "idle",
                                                 "startedAt": int((now - 7200) * 1000)}))
        (sd / "803.json").write_text(json.dumps({"pid": 803, "sessionId": "s2", "cwd": "/w/b", "status": "busy",
                                                 "startedAt": int((now - 1800) * 1000)}))
        (sd / "904.json").write_text(json.dumps({"pid": 904, "sessionId": "s9", "cwd": "/w/a",  # a reused pid
                                                 "startedAt": int((now - 90000) * 1000)}))
        (sd / "903.abc.key").write_text("SECRET")  # never read

        def oj(args, timeout=30):
            if args[:2] == ["terminal", "list"]:
                return {"terminals": [{"handle": "term_b", "ptyId": "pty-b"}]}
            return {"worktrees": [{"sessions": [{"sessionId": "pty-b", "pid": 801}]}]}
        with mock.patch.object(hq, "claude_proc_view", self._real_view):
            v = hq.claude_proc_view(runner, oj, [sd])
        by = {p["pid"]: p for p in v["procs"]}
        self.assertEqual(sorted(by), [803, 903, 904])  # node claude-helper is not claude
        self.assertTrue(v["panes_ok"])
        self.assertEqual((by[903]["pane"], by[903]["session"], by[903]["cwd"]), (None, "s1", "/w/a"))
        self.assertEqual((by[803]["pane"], by[803]["session"]), ("term_b", "s2"))
        self.assertEqual((by[904]["session"], by[904]["verified"]), (None, False))
        self.assertNotIn("SECRET", json.dumps(v))

        def oj_partial(args, timeout=30):  # a listed pane the diagnostics miss: no orphan can be trusted
            if args[:2] == ["terminal", "list"]:
                return {"terminals": [{"handle": "term_b", "ptyId": "pty-b"}, {"handle": "term_c", "ptyId": "pty-c"}]}
            return {"worktrees": [{"sessions": [{"sessionId": "pty-b", "pid": 801}]}]}
        with mock.patch.object(hq, "claude_proc_view", self._real_view):
            self.assertFalse(hq.claude_proc_view(runner, oj_partial, [sd])["panes_ok"])

    _real_view = staticmethod(hq.claude_proc_view)

    # `orca diagnostics memory` lists only the running app's pty registry; Orca's daemon.log maps the rest.
    LOG_PS = ["  1     0   99-00:00:00 /sbin/launchd",
                "900     1   3-00:00:00 /x/orca/daemon-host/macos/terminal-host-ab/app.noindex/Orca Agents.app/C/Orca Agents",
                "801   900   30:00 /usr/bin/login -flpq x", "802   801   30:00 -zsh",
                "803   802   30:00 claude --resume s2 --model opus[1m]",
                "811   900   02:00:00 /usr/bin/login -flpq x", "812   811   02:00:00 -zsh",
                "813   812   02:00:00 claude --resume s3 --model opus[1m]",
                "821     1   01:00:00 /usr/bin/login -flpq x"]  # not under a daemon: never a pane root

    def log_view(self, terms, diag, log_lines, ps=None, now=None):
        now = now or time.time()
        logd = self.tmp / "orca-logs"
        logd.mkdir(exist_ok=True)
        (logd / "daemon.log").write_text("".join(json.dumps(x) + "\n" for x in log_lines))
        runner = lambda cmd, timeout=10: (0, "\n".join(ps or self.LOG_PS), "") if cmd[0] == "ps" else (0, "", "")
        sd = self.tmp / "sess-log"
        sd.mkdir(exist_ok=True)
        for pid, sid, age in ((803, "s2", 1800), (813, "s3", 7200)):
            (sd / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": sid, "cwd": "/w/b", "status": "idle",
                                                        "startedAt": int((now - age) * 1000)}))

        def oj(args, timeout=30):
            return {"terminals": terms} if args[:2] == ["terminal", "list"] else {"worktrees": diag}
        with mock.patch.object(hq, "claude_proc_view", self._real_view):
            return hq.claude_proc_view(runner, oj, [sd])

    @staticmethod
    def spawn(pty, pid, age_s, now=None):
        ts = hq.dt.datetime.fromtimestamp((now or time.time()) - age_s, hq.dt.timezone.utc)
        return {"src": "daemon", "ts": ts.isoformat().replace("+00:00", "Z"), "pid": pid, "event": "session-created",
                "sessionId": pty}

    TERMS = [{"handle": "term_b", "ptyId": "w::/b@@bbbbbbbb"}, {"handle": "term_c", "ptyId": "w::/c@@cccccccc"}]

    def test_daemon_log_all_panes_in_diagnostics_reads_no_log(self):
        diag = [{"sessions": [{"sessionId": "w::/b@@bbbbbbbb", "pid": 801}, {"sessionId": "w::/c@@cccccccc", "pid": 811}]}]
        with mock.patch.object(hq, "_daemon_log_spawns", side_effect=AssertionError("log read")):
            v = self.log_view(self.TERMS, diag, [])
        self.assertTrue(v["panes_ok"], v["problem"])
        self.assertEqual(v["pane_sources"], {"diagnostics": 2})
        by = {p["pid"]: p["pane"] for p in v["procs"]}
        self.assertEqual(by, {803: "term_b", 813: "term_c"})

    def test_daemon_log_pane_missing_in_diagnostics_found_in_daemon_log(self):
        now = time.time()
        diag = [{"sessions": [{"sessionId": "w::/b@@bbbbbbbb", "pid": 801}]}]
        log = [self.spawn("w::/c@@cccccccc", 4242, 900000, now),  # an older spawn of the same pty: its pid is gone
               self.spawn("w::/c@@cccccccc", 811, 7200, now)]
        v = self.log_view(self.TERMS, diag, log, now=now)
        self.assertTrue(v["panes_ok"], v["problem"])
        self.assertEqual(v["pane_sources"], {"diagnostics": 1, "daemon_log": 1})
        by = {p["pid"]: p["pane"] for p in v["procs"]}
        self.assertEqual(by, {803: "term_b", 813: "term_c"})  # 813 is under a pane: never an orphan
        # the sweep lists a pty it knows without a pid as `pid: 0`: not mapped by diagnostics, so the log maps it
        diag0 = [{"sessions": [*diag[0]["sessions"], {"sessionId": "w::/c@@cccccccc", "pid": 0}]}]
        v = self.log_view(self.TERMS, diag0, log, now=now)
        self.assertTrue(v["panes_ok"], v["problem"])
        self.assertEqual(v["pane_sources"], {"diagnostics": 1, "daemon_log": 1})
        self.assertEqual({p["pid"]: p["pane"] for p in v["procs"]}[813], "term_c")
        v = self.log_view(self.TERMS, diag0, [], now=now)  # pid 0 and no log line: refused
        self.assertFalse(v["panes_ok"])
        self.assertIn("term_c", v["problem"])

    def test_daemon_log_pane_missing_in_both_still_refused_and_named(self):
        now = time.time()
        diag = [{"sessions": [{"sessionId": "w::/b@@bbbbbbbb", "pid": 801}]}]
        cases = {"not in daemon.log": [self.spawn("w::/x@@xxxxxxxx", 811, 7200, now)],
                 "reused pid": [self.spawn("w::/c@@cccccccc", 811, 30000, now)],  # 811 started 2 h ago, not 8 h
                 "not under a daemon": [self.spawn("w::/c@@cccccccc", 821, 3600, now)],
                 "dead pid": [self.spawn("w::/c@@cccccccc", 4242, 3600, now)],
                 "diagnostics' pid": [self.spawn("w::/c@@cccccccc", 801, 1800, now)]}
        for name, log in cases.items():
            with self.subTest(name):
                v = self.log_view(self.TERMS, diag, log, now=now)
                self.assertFalse(v["panes_ok"])
                self.assertIn("term_c (pty …cccccccc", v["problem"])
                self.assertTrue(v["problem"].startswith("1 listed pane(s) "), v["problem"])  # term_b is mapped
                self.assertEqual({p["pid"]: p["pane"] for p in v["procs"]}, {803: "term_b", 813: None})
        (self.tmp / "orca-logs" / "daemon.log").unlink()
        with mock.patch.object(hq, "claude_proc_view", self._real_view):
            v = hq.claude_proc_view(lambda cmd, timeout=10: (0, "\n".join(self.LOG_PS), "") if cmd[0] == "ps"
                                    else (0, "", ""), lambda a, timeout=30: {"terminals": self.TERMS} if a[:2] == [
                                        "terminal", "list"] else {"worktrees": diag}, [], log_dir=self.tmp / "none")
        self.assertFalse(v["panes_ok"])
        self.assertIn("no readable daemon.log", v["problem"])

    def test_daemon_log_slow_diagnostics_do_not_skew_the_start_check(self):
        """ps ages are relative to the ps sample: `orca diagnostics memory` taking 60 s must not fail every pane root
        (a slow sweep must not fail every log-mapped pane)."""
        now = time.time()
        clock = [now]
        diag = [{"sessions": [{"sessionId": "w::/b@@bbbbbbbb", "pid": 801}]}]
        logd = self.tmp / "orca-logs"
        logd.mkdir(exist_ok=True)
        (logd / "daemon.log").write_text(json.dumps(self.spawn("w::/c@@cccccccc", 811, 7200, now)) + "\n")
        runner = lambda cmd, timeout=10: (0, "\n".join(self.LOG_PS), "") if cmd[0] == "ps" else (0, "", "")

        def oj(args, timeout=30):
            if args[:2] == ["terminal", "list"]:
                return {"terminals": self.TERMS}
            clock[0] += 60  # a slow host process sweep
            return {"worktrees": diag}
        with mock.patch.object(hq, "claude_proc_view", self._real_view), \
                mock.patch.object(hq.time, "time", lambda: clock[0]):
            v = hq.claude_proc_view(runner, oj, [])
        self.assertTrue(v["panes_ok"], v["problem"])
        self.assertEqual(v["pane_sources"], {"diagnostics": 1, "daemon_log": 1})

    def test_daemon_log_ambiguous_log_match_refused(self):
        now = time.time()
        ps = [*self.LOG_PS, "831   900   02:00:00 /usr/bin/login -flpq x"]  # a second root born the same second
        diag = [{"sessions": [{"sessionId": "w::/b@@bbbbbbbb", "pid": 801}]}]
        for name, log, terms in (
                ("two verified pids for one pane", [self.spawn("w::/c@@cccccccc", 811, 7200, now),
                                                    self.spawn("w::/c@@cccccccc", 831, 7200, now)], self.TERMS),
                ("one pid logged for two panes", [self.spawn("w::/c@@cccccccc", 811, 7200, now),
                                                  self.spawn("w::/d@@dddddddd", 811, 7200, now)],
                 [*self.TERMS, {"handle": "term_d", "ptyId": "w::/d@@dddddddd"}])):
            with self.subTest(name):
                v = self.log_view(terms, diag, log, ps=ps, now=now)
                self.assertFalse(v["panes_ok"])
                self.assertIn("term_c", v["problem"])
                self.assertIsNone({p["pid"]: p["pane"] for p in v["procs"]}[813])

    def test_daemon_log_stop_rechecks_the_log_pid_fresh(self):
        """resume_stop_orphan rebuilds the real view (ps, diagnostics, daemon.log) right before SIGTERM: with the
        log-mapped pane root alive the verified orphan is stopped; once that root is gone the pane is unresolved,
        the map is incomplete and nothing is signalled."""
        now = time.time()
        logd = self.tmp / "orca-logs"
        logd.mkdir(exist_ok=True)
        (logd / "daemon.log").write_text(json.dumps(self.spawn("w::/c@@cccccccc", 811, 7200, now)) + "\n")
        sd = self.tmp / "sess-stop"
        sd.mkdir()
        (sd / "903.json").write_text(json.dumps({"pid": 903, "sessionId": self.SID, "cwd": self.WPATH,
                                                 "status": "idle", "startedAt": int((now - 3600) * 1000)}))
        orphan = "903     1   01:00:00 claude --plugin-dir /x --model opus[1m]"
        ps = [[*self.LOG_PS, orphan], [r for r in [*self.LOG_PS, orphan] if not r.startswith(("811", "812", "813"))]]
        cur = []

        def run(cmd, timeout=30, **kw):
            if cmd[0] == "ps":
                return 0, "\n".join(cur[0]), ""
            if cmd[0] == "lsof":
                return 0, f"p903\nfcwd\nn{self.WPATH}\n", ""
            raise AssertionError(cmd)

        def oj(args, timeout=30):
            if args[:2] == ["terminal", "list"]:
                return {"terminals": self.TERMS}
            return {"worktrees": [{"sessions": [{"sessionId": "w::/b@@bbbbbbbb", "pid": 801}]}]}
        sent = []

        def kill(pid, sig):
            sent.append((pid, sig))
            if sig == 0:
                raise ProcessLookupError
        self.kill = kill
        for rows, want in ((ps[1], False), (ps[0], True)):
            cur[:] = [rows]
            sent.clear()
            with mock.patch.object(hq, "claude_proc_view", self._real_view), \
                    mock.patch.object(hq, "run", run), mock.patch.object(hq, "orca_json", oj), \
                    mock.patch.object(hq, "claude_session_dirs", lambda: [sd]):
                ok, why = hq.resume_stop_orphan(903, self.SID, self.WPATH)
            self.assertEqual(ok, want, why)
            if want:
                self.assertEqual(sent[0], (903, hq.signal.SIGTERM))
            else:
                self.assertEqual(sent, [])
                self.assertIn("not signalled", why)


    def test_refuses_while_its_pane_is_live(self):
        self.task()
        self.transcript(tail=self.IDLE)
        self.terms = [{"handle": "term_old"}]
        code, out = self.run_cmd()
        self.assertEqual(code, 2)
        self.assertIn("still listed", out["refused"])
        self.assertFalse(self.created)

    def test_hand_resumed_pane_is_rebound_only_never_signalled(self):
        self.task()
        self.transcript(tail=self.MID)
        self.view["procs"] = [self.proc(61862, pane="term_hand", status="busy")]
        self.terms = [{"handle": "term_hand"}]
        code, out = self.run_cmd(stop_orphan=True, force=True)
        self.assertEqual(code, 0)
        self.assertEqual(out["rebound"], "term_hand")
        self.assertEqual((self.created, self.sent, self.kills), ([], [], []))
        t = self.handle()
        self.assertEqual(t["handle"], "term_hand")
        self.assertNotIn("lost_seen_ms", t)
        rows = hq.resume_lost_rows({"tasks": {"T7": {**t, "handle": "term_old"}}}, self.terms,
                                   [{"worktreeId": "wt7", "path": self.WPATH}], self.view)
        self.assertEqual((rows[0]["orphan_pid"], rows[0]["hand_resumed"]["pid"]), (None, 61862))
        self.assertIn("rebinds the handle only", rows[0]["suggest"])

    def test_refuses_an_orphan_without_stop_orphan_and_a_mid_turn_one(self):
        self.task()
        self.transcript(tail=self.IDLE)
        self.view["procs"] = [self.proc(903)]
        code, out = self.run_cmd()
        self.assertEqual(code, 2)
        self.assertEqual(out["orphan"]["pid"], 903)
        self.assertIn("--stop-orphan", out["refused"])
        self.transcript(tail=self.MID)
        code, out = self.run_cmd(stop_orphan=True)
        self.assertEqual(code, 2)
        self.assertIn("let the turn end", out["refused"])
        self.view["procs"] = [self.proc(903, status="busy")]  # the sessions file says busy: mid-turn too
        self.transcript(tail=self.IDLE)
        code, out = self.run_cmd(stop_orphan=True)
        self.assertIn("let the turn end", out["refused"])
        self.assertEqual((self.kills, self.created), ([], []))

    def test_never_signals_a_pid_outside_the_worktree_or_another_session(self):
        self.task()
        self.transcript(tail=self.IDLE)
        self.view["procs"] = [self.proc(501, cwd="/elsewhere"),           # its session, another cwd
                              self.proc(502, session="other-session"),    # its cwd, another conversation
                              self.proc(503, verified=False)]             # its cwd, no trustworthy sessions file
        code, out = self.run_cmd(stop_orphan=True)
        self.assertEqual(code, 2)
        self.assertEqual(sorted(p["pid"] for p in out["other"]), [501, 502, 503])
        code, out = self.run_cmd(stop_orphan=True, force=True)  # --force resumes next to them, never signals
        self.assertEqual(code, 0, out)
        self.assertIsNone(out["stop_orphan"])
        self.assertEqual(self.kills, [])
        self.assertEqual(len(self.created), 1)

    def test_stop_orphan_then_resume_with_explicit_model_guard_rebind_and_send(self):
        self.task()
        self.transcript(tail=self.IDLE)
        self.view["procs"] = [self.proc(903)]
        gone = set()

        def kill(pid, sig):
            self.assertEqual(pid, 903)
            if sig == 0 and pid in gone:
                raise ProcessLookupError
            self.kills.append((pid, sig))
            gone.add(pid)
        self.kill = kill
        code, out = self.run_cmd(stop_orphan=True)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.kills, [(903, hq.signal.SIGTERM)])
        cmd = self.created[0][self.created[0].index("--command") + 1]
        self.assertEqual(cmd, f"claude --resume {self.SID} --model opus {self.GUARD}")  # [models] agent, the guard
        self.assertEqual(self.handle()["handle"], "term_new")
        self.assertEqual(self.handle()["resumed"][0]["orphan"], 903)
        (ns,) = self.sent
        self.assertTrue(ns.text.startswith("Task T7: Orca restarted, you are resumed in the same conversation"))
        self.assertTrue(ns.mark_source)
        self.assertFalse(ns.user_asked)

    def test_model_flag_wins_and_dry_run_touches_nothing(self):
        self.task(model_flag="sonnet")
        self.transcript(tail=self.IDLE)
        code, out = self.run_cmd(dry_run=True)
        self.assertEqual(code, 0)
        self.assertIn(f"--resume {self.SID} --model sonnet ", out["command"])
        self.assertEqual((self.created, self.sent, self.handle()["handle"]), ([], [], "term_old"))

    def test_no_send_and_a_send_carries_user_asked_and_the_quote(self):
        self.task()
        self.transcript(tail=self.IDLE)
        code, out = self.run_cmd(no_send=True)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.sent, [])
        self.assertIn("--no-send", out["send_result"])
        self.task()
        code, out = self.run_cmd(user_asked=True, owner_quote="go on")
        self.assertEqual(code, 0, out)
        (ns,) = self.sent
        self.assertTrue(ns.user_asked)
        self.assertIn("(owner: \u201cgo on\u201d)", ns.text)

    def test_model_gates_and_a_missing_guard_file(self):
        self.transcript(tail=self.IDLE)
        self.task()
        Path(self.lean).unlink()  # the deny settings the start typed are gone: never resumed without them
        code, out = self.run_cmd()
        self.assertEqual(code, 2)
        self.assertIn("guard settings file(s)", out["refused"])
        Path(self.lean).write_text("{}")
        pol = self.tmp / "policy.toml"
        pol.write_text('[default]\nautonomy = "full"\n\n[models]\nagent = "claude-adv-2-0"\nadvisor = "claude-adv-2-0"\n'
                       '\n[advisor]\nenabled = true\n')
        self.task()  # [models] agent now names the advisor model: refused without the user's words
        code, out = self.run_cmd(dry_run=True)
        self.assertEqual(code, 2)
        self.assertIn("advisor model", out["refused"])
        self.task(model_flag="claude-adv-2-0")  # the start's explicit flag stands
        code, out = self.run_cmd(dry_run=True)
        self.assertEqual(code, 0, out)
        self.assertIn("--model claude-adv-2-0 ", out["command"])
        pol.write_text('[default]\nautonomy = "full"\n')
        self.task()  # no flag, no [models] agent: no --model typed
        code, out = self.run_cmd(dry_run=True)
        self.assertEqual((code, out["command"]), (0, f"claude --resume {self.SID} {self.GUARD}"))

    def test_lost_lists_a_transcript_result_and_the_hq_twin(self):
        self.task()
        self.transcript(tail=(_tr_line("assistant", [{"type": "text", "text": "HQ-RESULT: done — shipped abc"}],
                                       msg={"stop_reason": "end_turn"}),
                              json.dumps({"type": "system", "subtype": "turn_duration"})))
        self.view["procs"] = [self.proc(903), self.proc(10, session="hq-s", cwd="/h", pane="term_hq"),
                              {**self.proc(11, session="hq-s", cwd="/h"), "age_s": 99999}]
        st = json.loads(hq.STATE_FILE.read_text())
        st["hq_context"] = {"transcript": "/p/hq-s.jsonl"}
        rows = hq.resume_lost_rows(st, self.terms, [{"worktreeId": "wt7", "path": self.WPATH}], self.view)
        (r,) = rows
        self.assertEqual((r["orphan_pid"], r["result"]), (903, "HQ-RESULT: done — shipped abc"))
        self.assertIn("deliver that result", r["suggest"])
        self.assertEqual([p["pid"] for p in hq.hq_twins(st, self.view)], [11])

    def test_snapshot_groups_restart_orphans_and_captures_transcript_results(self):
        data, state, _, _ = with_task("x")
        for w in data["worktrees"]:
            for a in w.get("agents") or []:
                a["prompt"] = "something else"
        base = state["tasks"]["T1"]
        rms = NOW - 30_000
        state["result_gate_since_ms"] = rms - 5000
        for i in range(1, 6):
            state["tasks"][f"T{i}"] = {**base, "id": f"T{i}", "handle": f"term_gone{i}", "lost_seen_ms": NOW - 61_000}
        probe = {"T1": {"alive": True}, "T2": {"alive": True}, "T3": {"alive": True}, "T4": {"alive": False},
                 "T5": {"alive": True, "result": ("HQ-RESULT: blocked — need a key", rms)}}

        class Src(Fixture):
            def orphan_probe(self, lost):
                return {k: v for k, v in probe.items() if k in lost}
        self.addCleanup(hq._clock.__setitem__, "now", None)
        hq._clock["now"] = NOW
        with mock.patch.dict(os.environ, {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}):
            snap = hq.collect(Src(copy.deepcopy(data)), state=state, policy=GH_ON)
        (g,) = items(snap, "orca_restart_orphans")
        self.assertEqual((g["priority"], g["evidence"]), (1, ["T1", "T2", "T3"]))
        self.assertIn("hq.py resume --lost", g["why"])
        unmet = {hq.item_task_id(i): i for i in items(snap, "task_unmet")}
        self.assertEqual(sorted(unmet), ["T4", "T5"])  # T1-T3 ride in the group; T4 has no process
        self.assertIn("deliver it", unmet["T5"]["why"])
        self.assertEqual(snap["_updates"]["task_results"]["T5"]["line"], "HQ-RESULT: blocked — need a key")
        hq.merge_updates(state, snap["_updates"])
        self.assertEqual(state["tasks"]["T5"]["result_ms"], rms)
        self.assertIn("T5", [t["id"] for t, _ in hq.results_undelivered(state)])
        key = g["key"]
        self.assertEqual(state["restart_incident"]["seen"], ["T1", "T2", "T3"])
        probe["T3"] = {"alive": False}  # the incident stays open below the group size, same key
        hq._clock["now"] = NOW
        with mock.patch.dict(os.environ, {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}):
            snap = hq.collect(Src(copy.deepcopy(data)), state=state, policy=GH_ON)
        (g,) = items(snap, "orca_restart_orphans")
        self.assertEqual((g["key"], g["evidence"]), (key, ["T1", "T2"]))
        self.assertIn("3 lost, 1 handled", g["why"])
        self.assertNotIn("T1", [hq.item_task_id(i) for i in items(snap, "task_unmet")])
        state.pop("restart_incident")  # from scratch: two alive never open an incident, per-task items as before
        hq._clock["now"] = NOW
        with mock.patch.dict(os.environ, {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}):
            snap = hq.collect(Src(copy.deepcopy(data)), state=state, policy=GH_ON)
        self.assertFalse(items(snap, "orca_restart_orphans"))
        self.assertTrue(any("still alive outside Orca" in i["why"] for i in items(snap, "task_unmet")))
        self.assertEqual(snap["_updates"]["restart_incident"], hq.RESTART_KEEP)

    def test_orphan_probe_reads_the_live_session_and_a_transcript_result(self):
        self.transcript(tail=(_tr_line("assistant", [{"type": "text", "text": "HQ-RESULT: done — shipped abc"}],
                                       msg={"stop_reason": "end_turn"}),
                              json.dumps({"type": "system", "subtype": "turn_duration"})))
        self.view["procs"] = [self.proc(903)]
        out = hq.orphan_probe({"T7": self.WPATH, "T8": None})
        self.assertEqual((out["T7"]["alive"], out["T7"]["result"][0], out["T7"]["mid"]),
                         (True, "HQ-RESULT: done — shipped abc", False))
        self.assertEqual((out["T8"]["alive"], out["T8"]["result"]), (False, None))
        self.view["procs"] = []
        self.assertFalse(hq.orphan_probe({"T7": self.WPATH})["T7"]["alive"])

    def test_restart_incident_key_shrink_growth_unknown_and_close(self):
        """One incident wakes HQ once; a resume (the set shrinks) keeps the key, a newly lost task bumps
        it once, a probe that did not answer keeps everything, the incident closes when nobody is left."""
        alive = lambda *ids: {t: {"alive": True} for t in ids}  # noqa: E731
        lost = {t: None for t in ("T1", "T2", "T3")}
        g, inc = hq.restart_incident_step(None, lost, alive("T1", "T2", "T3"), 1000)
        self.assertEqual((g, inc["base"], inc["gen"]), (["T1", "T2", "T3"], "orca_restart_orphans:1000", 0))
        key = hq.restart_incident_key(inc)
        g2, up = hq.restart_incident_step(inc, {"T2": None, "T3": None}, alive("T2", "T3"), 2000)  # T1 resumed
        self.assertEqual((g2, up), (["T2", "T3"], hq.RESTART_KEEP))
        g3, up = hq.restart_incident_step(inc, {"T3": None, "T9": None}, alive("T3", "T9"), 3000)  # T9 new
        self.assertEqual((g3, up["seen"], up["gen"]), (["T3", "T9"], ["T1", "T2", "T3", "T9"], 1))
        self.assertNotEqual(hq.restart_incident_key(up), key)  # growth wakes HQ once more
        self.assertEqual(hq.restart_incident_key(up), key + "#1")
        g4, up4 = hq.restart_incident_step(up, {"T3": None, "T9": None}, {}, 4000)  # ps failed: unknown
        self.assertEqual((g4, up4), (["T3", "T9"], hq.RESTART_KEEP))
        g5, up5 = hq.restart_incident_step(up, {}, {}, 5000)  # all resumed
        self.assertEqual((g5, up5), ([], None))
        g6, _ = hq.restart_incident_step(up, {"T3": None}, {"T3": {"alive": False}}, 6000)  # its process died
        self.assertEqual(g6, [])
        seen = {"T1": 700, "T2": 650, "T3": None}  # a watcher poll and an HQ snapshot both open it: one key
        k1 = hq.restart_incident_step(None, lost, alive("T1", "T2", "T3"), 1000, seen)[1]
        k2 = hq.restart_incident_step(None, lost, alive("T1", "T2", "T3"), 1999, seen)[1]
        self.assertEqual((k1["base"], k1["first_ms"]), ("orca_restart_orphans:650", 650))
        self.assertEqual(hq.restart_incident_key(k1), hq.restart_incident_key(k2))
        st = {"restart_incident": {"base": "k"}}
        hq.merge_updates(st, {"restart_incident": hq.RESTART_KEEP, "baseline_ms": 1, "pr_cache": {}})
        self.assertEqual(st["restart_incident"], {"base": "k"})
        hq.merge_updates(st, {"restart_incident": None, "baseline_ms": 1, "pr_cache": {}})
        self.assertNotIn("restart_incident", st)

    # ---- «quiet N min» and the parked hint only with a second signal
    TOOL_RESULT = (_tr_line("assistant", [{"type": "tool_use", "id": "x", "name": "Bash", "input": {}}],
                            msg={"stop_reason": "tool_use"}),
                   _tr_line("user", [{"type": "tool_result", "tool_use_id": "x", "content": "ok"}]))

    def lost_row(self):
        rows = hq.resume_lost_rows(json.loads(hq.STATE_FILE.read_text()), self.terms,
                                   [{"worktreeId": "wt7", "path": self.WPATH}], self.view)
        return rows[0]

    def test_parked_hint_needs_quiet_tool_record_and_second_signal(self):
        self.task()
        self.transcript(tail=self.TOOL_RESULT, age_s=40 * 60)
        self.view["procs"] = [{**self.proc(903), "tool_children": 0}]
        r = self.lost_row()
        self.assertTrue(r["parked"])
        self.assertTrue(r["turn"].startswith("quiet 40 min: "), r["turn"])
        self.assertEqual(r["hint"], "parked: `--stop-orphan --force` may be considered")
        self.assertIn("--stop-orphan --force", r["suggest"])
        for why, proc, extra in (("a tool shell runs under it", {"tool_children": 1}, None),
                                 ("no child info", {}, None),
                                 ("its sessions status is busy", {"tool_children": 0, "status": "busy"}, None),
                                 ("a subagent wrote recently", {"tool_children": 0}, "subagent")):
            with self.subTest(why):
                sub = self.proj / self.SID / "subagents"
                if extra:
                    sub.mkdir(parents=True, exist_ok=True)
                    (sub / "agent-1.jsonl").write_text("{}\n")
                p = self.proc(903, status=proc.pop("status", "idle"))
                p.pop("tool_children", None)
                self.view["procs"] = [{**p, **proc}]
                r = self.lost_row()
                self.assertIsNone(r["parked"])
                self.assertIsNone(r["hint"])
                self.assertTrue(r["turn"].startswith("mid-turn (quiet 40 min): "), r["turn"])
                self.assertNotIn("--force", r["suggest"])
                if extra:
                    shutil.rmtree(self.proj / self.SID)
        self.view["procs"] = [{**self.proc(903), "tool_children": 0}]  # an old subagent file is no activity
        sub = self.proj / self.SID / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-1.jsonl").write_text("{}\n")
        os.utime(sub / "agent-1.jsonl", (time.time() - 3600, time.time() - 3600))
        self.assertTrue(self.lost_row()["parked"])

    def test_short_quiet_stays_mid_turn_and_waiting_is_parked_at_once(self):
        self.task()
        self.transcript(tail=self.TOOL_RESULT, age_s=(hq.RESUME_PARKED_QUIET_MIN - 1) * 60)
        self.view["procs"] = [{**self.proc(903), "tool_children": 0}]
        r = self.lost_row()
        self.assertEqual((r["parked"], r["hint"]), (None, None))
        self.assertTrue(r["turn"].startswith("mid-turn: "), r["turn"])
        self.transcript(tail=self.TOOL_RESULT, age_s=5 * 60)  # five minutes after a restart, on a dialog
        self.view["procs"] = [{**self.proc(903, status="waiting"), "tool_children": 0}]
        r = self.lost_row()
        self.assertTrue(r["parked"])
        self.assertIn("waits on a dialog no pane can answer", r["suggest"])
        self.view["procs"] = [{**self.proc(903, status="waiting"), "tool_children": 1}]  # a shell still runs
        r = self.lost_row()
        self.assertIsNone(r["parked"])
        self.assertIn("re-run `hq.py resume --lost` later", r["suggest"])
        self.assertNotIn("--force", r["suggest"])
        self.transcript(tail=self.IDLE)  # waiting, but its turn ended: a plain --stop-orphan, no «still runs» claim
        r = self.lost_row()
        self.assertEqual(r["turn"], "idle")
        self.assertTrue(r["suggest"].endswith("resume --task T7 --stop-orphan"), r["suggest"])

    def test_task_resume_names_the_hint_and_never_relaxes_force(self):
        self.task()
        self.transcript(tail=self.TOOL_RESULT, age_s=40 * 60)
        self.view["procs"] = [{**self.proc(903), "tool_children": 0}]
        code, out = self.run_cmd(stop_orphan=True)
        self.assertEqual(code, 2)
        self.assertTrue(out["parked"])
        self.assertIn("may be considered", out["refused"])
        self.assertEqual((self.kills, self.created), ([], []))
        self.view["procs"] = [{**self.proc(903), "tool_children": 2}]
        code, out = self.run_cmd(stop_orphan=True)
        self.assertEqual(code, 2)
        self.assertIn("let the turn end", out["refused"])
        self.assertNotIn("may be considered", out["refused"])

    def test_proc_view_counts_tool_shells_not_helpers(self):
        now = time.time()
        ps = "\n".join(["903     1   02:00:00 claude --model x",
                        "910   903   02:00:00 node /x/start.mjs", "911   903   02:00:00 /opt/homebrew/bin/deja mcp",
                        "912   903   00:30 caffeinate -i -t 300", "913   903   20:00 /bin/zsh -c -l \\builtin setopt X",
                        "914   903   00:01 /bin/zsh -c source /x/snap.sh", "915   913   00:01 sleep 9"])
        runner = lambda cmd, timeout=10: (0, ps, "") if cmd[0] == "ps" else (0, "p903\nfcwd\nn/w/a\n", "")  # noqa: E731
        sd = self.tmp / "sess"
        sd.mkdir()
        (sd / "903.json").write_text(json.dumps({"pid": 903, "sessionId": "s1", "startedAt": int((now - 7200) * 1000)}))
        with mock.patch.object(hq, "claude_proc_view", self._real_view):
            v = hq.claude_proc_view(runner, None, [sd], panes=False)
        self.assertEqual(v["procs"][0]["tool_children"], 2)

    # ---- `resume --lost` writes no file, with or without --dry-run
    def test_lost_listing_writes_no_file_through_main(self):
        self.task()
        self.transcript(tail=self.IDLE)

        def listing():
            return {str(f): f.stat().st_mtime_ns for f in self.tmp.rglob("*") if f.is_file()}
        before = listing()
        for argv in (["resume", "--lost"], ["resume", "--lost", "--dry-run"]):
            with self.subTest(argv=argv):
                buf = io.StringIO()
                with mock.patch.object(sys, "argv", ["hq.py", *argv]), contextlib.redirect_stdout(buf):
                    hq.main()
                out = json.loads(buf.getvalue())
                self.assertEqual(out["lost"][0]["task"], "T7")
                self.assertEqual("note" in out, "--dry-run" in argv)
                self.assertEqual(listing(), before)  # state.json, state.lock, actions.log: untouched

    # ---- the rebind-only path writes a timeline line and names a live twin
    def test_rebind_only_writes_timeline_and_names_a_twin(self):
        lines = []
        tl = mock.patch.object(hq, "timeline", lambda text, *a, **k: lines.append(text))
        tl.start()  # stopped in finally, before tearDown: a second patch of hq.timeline in self.patches would leak
        try:
            self._rebind_twin_body(lines)
        finally:
            tl.stop()

    def _rebind_twin_body(self, lines):
        self.task()
        self.transcript(tail=self.TOOL_RESULT, age_s=40 * 60)
        self.terms = [{"handle": "term_hand"}]
        self.view["procs"] = [self.proc(61862, pane="term_hand", status="busy"),
                              {**self.proc(903), "tool_children": 0}]
        code, out = self.run_cmd(dry_run=True)
        self.assertEqual((code, out["orphan"]["pid"], lines), (0, 903, []))
        code, out = self.run_cmd()
        self.assertEqual(code, 0, out)
        self.assertEqual((out["rebound"], out["orphan"]["pid"], out["orphan_check"]), ("term_hand", 903, "ok"))
        self.assertEqual(out["orphan"]["turn"], "no tool shell under it, status idle")  # its own state, not the
        self.assertIn("A TWIN: the old process 903", out["note"])                     # shared transcript's
        self.assertNotIn("argv", json.dumps(out["orphan"]))
        (line,) = lines
        self.assertIn("rebound to its hand-resumed pane term_hand", line)
        self.assertIn("old process 903", line)
        self.assertEqual(self.handle()["resumed"][-1]["twin"], 903)
        self.assertEqual((self.kills, self.created, self.sent), ([], [], []))
        lines.clear()
        self.task()
        self.view = {"procs": [self.proc(61862, pane="term_hand")], "panes_ok": True, "problem": None}
        code, out = self.run_cmd()
        self.assertEqual((out["orphan"], out["orphan_check"]), (None, "ok"))
        self.assertNotIn("old process", lines[0])
        lines.clear()
        self.task()
        self.view = {"procs": [self.proc(61862, pane="term_hand"), {**self.proc(903), "tool_children": 2}],
                     "panes_ok": True, "problem": None}
        code, out = self.run_cmd()
        self.assertEqual(out["orphan"]["turn"], "busy: 2 tool shell(s) run under it")
        lines.clear()
        self.task()
        self.view = {"procs": [self.proc(61862, pane="term_hand"), self.proc(903)], "panes_ok": False,
                     "problem": "1 listed pane(s) have no pid"}
        code, out = self.run_cmd()
        self.assertIsNone(out["orphan"])
        self.assertTrue(out["orphan_check"].startswith("unknown: "))
        self.assertIn("orphan check unknown", lines[0])

    # ---- --stop-orphan reaches a twin on the rebind-only path, and after the rebind
    def allow_kill(self, pid):
        gone = set()

        def kill(p, sig):
            self.assertEqual(p, pid)  # never the paned process, never another pid
            if sig == 0 and p in gone:
                raise ProcessLookupError
            self.assertEqual(sig, hq.signal.SIGTERM)
            self.kills.append((p, sig))
            gone.add(p)
        self.kill = kill

    def twin_view(self, kids=0, extra=()):
        self.view = {"procs": [self.proc(61862, pane="term_hand", status="busy"),
                               {**self.proc(903), "tool_children": kids}, *extra], "panes_ok": True, "problem": None}

    def test_stop_orphan_stops_the_twin_on_the_rebind_path(self):
        self.task()
        self.transcript(tail=self.IDLE)
        self.terms = [{"handle": "term_hand"}]
        self.twin_view()
        code, out = self.run_cmd(stop_orphan=True, dry_run=True)
        self.assertEqual((code, out["stop_twin"], self.kills, self.handle()["handle"]), (0, 903, [], "term_old"))
        self.allow_kill(903)
        code, out = self.run_cmd(stop_orphan=True)
        self.assertEqual(code, 0, out)
        self.assertEqual((out["rebound"], out["twin_stopped"]), ("term_hand", True))
        self.assertEqual(self.kills, [(903, hq.signal.SIGTERM)])
        self.assertEqual((self.created, self.sent), ([], []))

    def test_a_busy_twin_needs_force_and_nothing_is_rebound_before(self):
        self.task()
        self.transcript(tail=self.IDLE)
        self.terms = [{"handle": "term_hand"}]
        self.twin_view(kids=2)
        code, out = self.run_cmd(stop_orphan=True)
        self.assertEqual(code, 2)
        self.assertIn("busy: 2 tool shell(s)", out["refused"])
        self.assertEqual((self.handle()["handle"], self.kills), ("term_old", []))  # a re-run still reaches it
        self.allow_kill(903)
        code, out = self.run_cmd(stop_orphan=True, force=True)
        self.assertEqual((code, out["twin_stopped"], self.kills), (0, True, [(903, hq.signal.SIGTERM)]))

    def test_after_the_rebind_stop_orphan_still_reaches_the_twin(self):
        self.task(handle="term_hand")  # already rebound by an earlier plain `resume --task`
        self.transcript(tail=self.IDLE)
        self.terms = [{"handle": "term_hand"}]
        self.twin_view()
        code, out = self.run_cmd()
        self.assertEqual(code, 2)
        self.assertIn("still listed", out["refused"])  # without --stop-orphan: today's refusal
        self.allow_kill(903)
        code, out = self.run_cmd(stop_orphan=True)
        self.assertEqual((code, out["pane"], out["twin_stopped"]), (0, "term_hand", True), out)
        self.assertNotIn("rebound", out)

    def test_twin_stop_refuses_two_orphans_a_daemon_and_an_unknown_map(self):
        self.task()
        self.transcript(tail=self.IDLE)
        self.terms = [{"handle": "term_hand"}]
        self.twin_view(extra=[self.proc(904)])
        code, out = self.run_cmd(stop_orphan=True)
        self.assertEqual((code, len(out["orphans"])), (2, 2))
        self.twin_view()
        self.view["panes_ok"], self.view["problem"] = False, "1 listed pane(s) have no pid"
        code, out = self.run_cmd(stop_orphan=True)
        self.assertEqual(code, 2)
        self.assertIn("orphan check is unknown", out["refused"])
        self.twin_view()
        self.view["procs"][1]["argv"] = "/Applications/Orca.app/Contents/MacOS/claude --resume x"
        ok, why = hq.resume_stop_orphan(903, self.SID, self.WPATH)  # os.kill is never reached (no_kill raises)
        self.assertFalse(ok)
        self.assertIn("terminal-host daemon", why)

    # ---- process lines print flag names, never argv values
    def test_process_lines_print_flag_names_only(self):
        secret = "sk-SENT" + "INEL-41b7"  # from parts: a secret scan of this file never matches it
        argv = f"claude --model x --append-system-prompt {secret} --api-key={secret} -AbC123 please fix {secret}"
        p = {**self.proc(903), "argv": argv}
        line = hq._proc_line(p)
        self.assertEqual(line["flags"], ["--model", "--append-system-prompt", "--api-key"])
        self.assertNotIn("argv", line)
        st = {"hq_context": {"transcript": f"/x/{self.SID}.jsonl"}}
        twins = hq.hq_twins(st, {"procs": [{**p, "age_s": 10}, {**p, "pid": 904, "age_s": 99}]})
        self.task()
        self.transcript(tail=self.IDLE)
        self.view["procs"] = [p]
        code, out = self.run_cmd()  # an orphan without --stop-orphan: refused, the orphan line printed
        self.assertEqual(code, 2)
        self.view["procs"] = [{**p, "session": None, "verified": False}]
        code2, out2 = self.run_cmd()  # `other`
        self.assertEqual(code2, 2)
        for shown in (line, twins, out, out2):
            self.assertNotIn(secret, json.dumps(shown))
        self.assertEqual(out2["other"][0]["flags"], ["--model", "--append-system-prompt", "--api-key"])

    # ---- flags of the original launch outside guard and --model
    def flags_run(self, launch_cmd, **kw):
        self.task(launch_cmd=launch_cmd, **kw)
        self.transcript(tail=self.IDLE)
        self.view["procs"] = []
        logged = []
        with mock.patch.object(hq, "log_action", lambda e: logged.append(json.dumps(e))):
            code, out = self.run_cmd()
        return code, out, logged

    def test_flags_carried_verbatim_and_redacted(self):
        code, out, logged = self.flags_run(f"CLAUDE_CONFIG_DIR=/p claude --model opus {self.GUARD} "
                                           "--append-system-prompt 'SENTINEL-SECRET x'")
        self.assertEqual(code, 0, out)
        self.assertEqual((out["dropped_flags"], out["carried_flags"]), (["--append-system-prompt"], ["--append-system-prompt"]))
        cmd = self.created[0][self.created[0].index("--command") + 1]
        self.assertTrue(cmd.endswith(f"{self.GUARD} --append-system-prompt 'SENTINEL-SECRET x'"), cmd)
        self.assertTrue(out["command"].endswith("--append-system-prompt …"))
        self.assertNotIn("SENTINEL", json.dumps(out) + "".join(logged))

    def test_flags_dry_run_shows_dropped_and_env_u_is_no_flag(self):
        self.created.clear()
        self.task(launch_cmd=f"env -u CLAUDE_CONFIG_DIR claude --model opus {self.GUARD} --verbose")
        self.transcript(tail=self.IDLE)
        code, out = self.run_cmd(dry_run=True)
        self.assertEqual((code, out["dropped_flags"], out["carried_flags"]), (0, ["--verbose"], ["--verbose"]))
        self.assertEqual(self.created, [])
        self.task(launch_cmd=f"env -u CLAUDE_CONFIG_DIR claude --model opus {self.GUARD}")
        code, out = self.run_cmd(dry_run=True)
        self.assertEqual((out["dropped_flags"], out["carried_flags"]), ([], None))  # `-u` is the launcher's
        self.task()  # no launch_cmd: not compared, said so
        code, out = self.run_cmd(dry_run=True)
        self.assertIsNone(out["dropped_flags"])
        self.assertIn("no launch_cmd", out["flags_note"])

    def test_flags_refusals_on_permission_flags(self):
        gone = "/nonexistent/mcp.json"
        real = self.tmp / "mcp.json"
        real.write_text("{}")
        for why, launch, refused in (
                ("a permission flag with a path that is gone", f"claude --model o {self.GUARD} --mcp-config {gone}",
                 "--mcp-config"),
                ("a no-value permission flag with a word after it", f"claude --model o {self.GUARD} --strict-mcp-config oops",
                 None),
                ("the guard adds a flag the launch never had", f"claude --model o --settings {self.lean}",
                 "would add flag(s) the original launch did not have: --dangerously-skip-permissions"),
                ("a settings value differs", "claude --model o --dangerously-skip-permissions --settings /x/other.json",
                 "differ from the original launch: --settings"),
                ("unparsable", "claude --model 'o", "does not parse")):
            with self.subTest(why):
                self.created.clear()
                code, out, logged = self.flags_run(launch)
                if refused is None:  # a word after a no-value flag: a value or a positional prompt, unknown
                    self.assertEqual(code, 2, out)
                    self.assertIn("cannot be carried verbatim", out["refused"])
                else:
                    self.assertEqual(code, 2, out)
                    self.assertIn(refused, out["refused"])
                self.assertEqual(self.created, [])
                self.assertNotIn("/x/other.json", out["refused"])
        self.created.clear()
        code, out, _ = self.flags_run(f"claude --model o {self.GUARD} --mcp-config {real}")  # path exists: carried
        self.assertEqual((code, out["carried_flags"]), (0, ["--mcp-config"]))
        self.assertIn(f"--mcp-config {real}", self.created[0][self.created[0].index("--command") + 1])

    def test_flag_groups_skip_an_env_assignment_ending_in_claude(self):
        g = hq.claude_flag_groups("CLAUDE_CONFIG_DIR=/x/claude claude --model o --settings /x/lean.json")
        self.assertEqual([n for n, _ in g], ["--model", "--settings"])
        self.assertIsNone(hq.claude_flag_groups("env -u CLAUDE_CONFIG_DIR /usr/bin/node x"))

    def test_resume_task_send_polls_like_start_and_counts_one_refusal(self):
        """`resume --task`'s send is start_send_pointer's poll (screen_agent, quiet polls, the RESUME_AGENT_WAIT_S
        budget); a refusal that outlives it is counted once."""
        args = SimpleNamespace(user_asked=True, owner_quote="go", text=None)
        clock, sends = FakeClock(), []

        def slow(ns):
            sends.append(ns)
            return (0, {"ok": True}) if len(sends) > 3 else (2, {"refused": NO_AGENT})
        code, out = hq.resume_send("term_new", "T9", args, sender=slow, clock=clock, sleep=clock.sleep)
        self.assertEqual((code, out["tries"]), (0, 4))
        ns = sends[0]
        self.assertEqual((ns.screen_agent, ns.quiet_refusal, ns.same_session, ns.mark_source, ns.no_render_retry,
                          ns.user_asked), (True, True, True, True, False, True))
        self.assertTrue(ns.text.startswith("Task T9: ") and ns.text.endswith("(owner: \u201cgo\u201d)"))
        self.assertEqual(ns.reason, "resume T9 after an Orca restart")
        clock2, never = FakeClock(), []
        with mock.patch.object(hq, "record_refusal") as rr:
            code, out = hq.resume_send("term_new", "T9", args, sender=lambda a: never.append(a) or (2, {"refused": NO_AGENT}),
                                       clock=clock2, sleep=clock2.sleep)
        self.assertEqual((code, out["wait_budget_s"]), (2, hq.RESUME_AGENT_WAIT_S))
        self.assertGreater(len(never), 1)
        rr.assert_called_once()
        fast = []
        code, out = hq.resume_send("term_new", "T9", args, sender=lambda a: fast.append(a) or (0, {"ok": True}),
                                   clock=FakeClock(), sleep=lambda s: self.fail("no wait"))
        self.assertEqual((code, len(fast)), (0, 1))

    def test_a_gone_file_flag_is_never_carried(self):
        code, out, _ = self.flags_run(f"claude --model o {self.GUARD} --append-system-prompt-file /nonexistent/l.md")
        self.assertEqual((code, out["dropped_flags"], out["carried_flags"]), (0, ["--append-system-prompt-file"], None))
        self.assertIn("not carried", out["flags_note"])
        self.assertNotIn("append-system-prompt-file", self.created[0][self.created[0].index("--command") + 1])


def _drop_case(kind):
    """A synthetic transcript tail per API-error shape: an answer, the error record, then non-message records."""
    texts = {"connection_failed": "API Error: Connection lost mid-response. The response above may be incomplete.",
             "stream_idle_timeout": "API Error: The response stopped arriving. The response above may be incomplete.",
             "computer_slept": "API Error: Your computer went to sleep mid-response. The response above may be "
                               "incomplete.",
             "auth_revoked": "Failed to authenticate: OAuth token revoked. Please log in again.",
             "login_expired": "Login expired \u00b7 Please run /login"}
    drops = ("connection_failed", "stream_idle_timeout", "computer_slept")
    key = "connection_failed" if kind == "legacy_none" else kind
    err = {"type": "assistant", "uuid": f"e-{kind}", "parentUuid": "a-0", "timestamp": "2026-01-05T10:00:00.000Z",
           "isApiErrorMessage": True, "apiError": key if kind in drops else None,
           "error": "server_error" if key in drops else "authentication_failed",
           "message": {"model": "<synthetic>", "role": "assistant", "content": [{"type": "text", "text": texts[key]}]}}
    answer = {"type": "assistant", "uuid": "a-0", "timestamp": "2026-01-05T09:59:00.000Z",
              "message": {"role": "assistant", "content": [{"type": "text", "text": "Running the tests now."}]}}
    return [answer, err, {"type": "last-prompt"}, {"type": "ai-title"}]


API_DROP_CASES = {"stale_connection_a": _drop_case("connection_failed"),
                  "stale_connection_b": _drop_case("connection_failed"),
                  "watchdog": _drop_case("stream_idle_timeout"), "legacy_none": _drop_case("legacy_none"),
                  "computer_slept": _drop_case("computer_slept"), "auth_revoked": _drop_case("auth_revoked"),
                  "login_expired": _drop_case("login_expired")}
# a task pane after a drop: the error line, the empty prompt, a status bar whose «resets in» is no limit line
SCREEN_AFTER_DROP = ["  Listed 1 directory", "⏺ API Error: Connection lost mid-response. The response above may be "
                     "incomplete.", "─" * 80, "❯", "─" * 80,
                     "  [Opus 4] │ app git:(feature) │ Context ██░░░░░░░░ 21% │ Usage █░░░░░░░░░ 12% (resets in 3h)",
                     "  ⏵⏵ accept edits on (shift+tab to cycle)"]


def _api_err(text, error="server_error", api_error=None, uuid="e-syn", ts="2026-01-05T10:00:00.000Z"):
    return {"type": "assistant", "uuid": uuid, "timestamp": ts, "isApiErrorMessage": True, "apiError": api_error,
            "error": error, "message": {"model": "<synthetic>", "role": "assistant",
                                        "content": [{"type": "text", "text": text}]}}


class AutoResumeClass(unittest.TestCase):
    """The detector: only the transcript's last API-error record; a never-class wins over a drop match."""

    def test_the_recorded_shapes_classify(self):
        want = {"stale_connection_a": "drop", "stale_connection_b": "drop", "watchdog": "drop",
                "legacy_none": "drop", "computer_slept": "drop", "auth_revoked": "never", "login_expired": "never"}
        for case, cls in want.items():
            err = next(r for r in API_DROP_CASES[case] if r.get("isApiErrorMessage"))
            self.assertEqual(hq.api_drop_class(err), cls, case)

    def test_each_resume_and_never_pattern(self):
        drop = ["API Error: Connection lost mid-response. The response above may be incomplete.",
                "API Error: The response stopped arriving. The response above may be incomplete.",
                "API Error: read ECONNRESET", "API Error: socket hang up", "API Error: fetch failed",
                'API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}']
        for text in drop:
            self.assertEqual(hq.api_drop_class(_api_err(text)), "drop", text)
        never = [("API Error: Connection lost mid-response · usage limit reached · resets in 2h", "server_error"),
                 ("You've hit your limit · resets 5pm (UTC)", "rate_limit"),
                 ("Claude usage limit reached. Your limit will reset at 5pm", "server_error"),
                 ("API Error: 401 OAuth access token is invalid", "authentication_failed"),
                 ("API Error: 403 forbidden: socket hang up", "server_error"),
                 ("API Error: 400 prompt is too long: 210000 tokens > 200000 maximum", "invalid_request"),
                 ('API Error: 400 {"type":"invalid_request_error"} fetch failed', "server_error"),
                 ("API Error: permission denied by a PreToolUse hook (ECONNRESET)", "server_error"),
                 ("API Error: something new", "server_error")]  # an unlisted API error: HQ looks
        for text, err in never:
            self.assertEqual(hq.api_drop_class(_api_err(text, error=err)), "never", text)

    def test_prose_and_tool_output_never_match(self):
        prose = {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "curl: (56) Recv failure: ECONNRESET; fetch failed; 529 overloaded. "
                                     "Resend your message to try again"}]}}
        self.assertIsNone(hq.api_drop_class(prose))
        tool = {"type": "user", "uuid": "u1", "message": {"role": "user", "content": [
            {"type": "tool_result", "content": "API Error: Connection lost mid-response"}]}}
        self.assertIsNone(hq.api_drop_class(tool))

    def test_only_the_last_message_record_counts(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        f = d / "s.jsonl"
        recs = API_DROP_CASES["stale_connection_a"]  # error, then last-prompt / ai-title records
        f.write_text("".join(json.dumps(r) + "\n" for r in recs))
        last = hq.api_drop_last(f)
        self.assertEqual((last["cls"], last["uuid"]), ("drop", recs[1]["uuid"]))
        self.assertEqual(last["ms"], hq._iso_ms("2026-01-05T10:00:00.000Z"))
        nudge = {"type": "user", "uuid": "u2", "message": {"role": "user", "content": "[from OpenHQ] continue"}}
        f.write_text("".join(json.dumps(r) + "\n" for r in [*recs, nudge]))
        self.assertIsNone(hq.api_drop_last(f))  # HQ (or anyone) already answered: not a drop any more
        self.assertIsNone(hq.api_drop_last(d / "missing.jsonl"))
        self.assertIsNone(hq.api_drop_last(None))


class AutoResume(TempState):
    """The parked watcher's auto-resume pass on recorded drop shapes: backoff 1/3/10 min after each drop, cap 3 per
    2 h, network probe first (not counted), no double nudge, never a limit or a dialog, a refusal is not an attempt."""

    H = "term_a1b2c3d4"

    def setUp(self):
        super().setUp()
        self.tx = self.tmp / "session.jsonl"
        self.drops = 0
        self.err_ms = hq._iso_ms("2026-01-05T10:00:00.000Z")
        self.write_drop(self.err_ms)
        with hq.locked_state() as st:
            st.setdefault("tasks", {})["T9"] = {
                "id": "T9", "status": "running", "agent": "claude", "repo": "web-app", "handle": self.H,
                "worktree_id": "wt::/w/web-app-feature", "user_asked": True, "created_ms": self.err_ms - 600_000}
        self.net = True
        self.screen = list(SCREEN_IDLE_CLAUDE)
        self.result = (0, {"ok": True, "delivered": "yes"})
        self.sends = []

    def write_drop(self, ms, case="stale_connection_a"):
        self.drops += 1
        recs = copy.deepcopy(API_DROP_CASES[case])
        err = next(r for r in recs if r.get("isApiErrorMessage"))
        err["uuid"] = f"err-{self.drops}"
        err["timestamp"] = dt_iso(ms)
        prior = self.tx.read_text() if self.tx.exists() else ""
        self.tx.write_text(prior + "".join(json.dumps(r) + "\n" for r in recs))

    def move_on(self):
        with self.tx.open("a") as fh:
            fh.write(json.dumps({"type": "user", "uuid": f"u{self.drops}", "message": {"role": "user",
                                                                                       "content": "continue"}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "uuid": f"a{self.drops}", "message": {
                "role": "assistant", "content": [{"type": "text", "text": "working"}]}}) + "\n")

    def items(self, kind="turn_failed"):  # collect's real key shape: kind:<paneKey>:<turn ms>, no task id in it
        return [{"kind": kind, "key": f"{kind}:tab-1:leaf-1:{self.err_ms}", "handle": self.H, "priority": 2,
                 "why": "turn ended with outcome 'failure'"}]

    def run_at(self, ms, items=None):
        hq._clock["now"] = ms
        snap = {"workspaces": [{"worktree_id": "wt::/w/web-app-feature", "path": "/w/web-app-feature",
                                "agents": [{"agent": "claude", "state": "done", "handle": self.H, "task": "T9"},
                                           {"agent": "claude", "state": "done", "handle": "term_hq"}]}],
                "attention": self.items() if items is None else items}
        probes = []

        def send(a):
            self.sends.append(a)
            return self.result
        owned = hq.auto_resume_pass(snap, sender=send, transcript_fn=lambda p, t: self.tx,
                                    probe=lambda: probes.append(1) or self.net,
                                    screen_fn=lambda h: {"tail": self.screen, "draft": None})
        return owned, probes

    def entry(self):
        return hq.load_state()["auto_resume"]["T9"]

    def test_waits_a_minute_then_types_the_fixed_line_once(self):
        owned, probes = self.run_at(self.err_ms + 30_000)
        self.assertEqual((self.sends, probes), ([], []))  # not due: no probe either
        self.assertEqual(owned, {self.items()[0]["key"]})
        self.assertEqual(self.entry()["status"], "pending")
        owned, probes = self.run_at(self.err_ms + 61_000)
        self.assertEqual(len(self.sends), 1)
        a = self.sends[0]
        self.assertEqual((a.terminal, a.text, a.enter, a.interrupt, a.force), (self.H, hq.AUTO_RESUME_TEXT, True,
                                                                              False, False))
        self.assertTrue(a.reason.startswith("auto-resume after API drop (T9, 1/3)"), a.reason)
        self.assertEqual((a.user_asked, a.for_kind), (True, "turn_failed"))
        self.assertEqual(owned, {self.items()[0]["key"]})
        self.run_at(self.err_ms + 200_000)  # the same drop: never typed twice
        self.assertEqual(len(self.sends), 1)
        self.assertEqual(hq.auto_resume_view(hq.load_state(), "T9", self.err_ms + 200_000), "owned")
        self.move_on()
        owned, _ = self.run_at(self.err_ms + 260_000, items=[])
        self.assertEqual((owned, self.entry()["status"]), (set(), "resumed"))
        self.assertIsNone(hq.auto_resume_view(hq.load_state(), "T9", self.err_ms + 260_000))
        rows = [json.loads(l) for l in hq.ACTIONS_LOG.read_text().splitlines()]
        self.assertEqual([(r["action"], r.get("n"), r.get("delivered")) for r in rows], [("auto_resume", 1, "yes")])

    def test_the_guard_rechecks_the_drop_at_send_time(self):
        self.run_at(self.err_ms + 61_000)
        guard = self.sends[0].quiet_guard
        agent = {"state": "done"}
        self.assertIsNone(guard({"tail": SCREEN_IDLE_CLAUDE}, None))
        self.move_on()
        self.assertIn("no longer the session's last record", guard({"tail": SCREEN_IDLE_CLAUDE}, None))
        self.assertIn("dialog", guard({"tail": ["Do you want to proceed?", "❯ 1. Yes", "  2. No"]}, agent) or "")

    def test_backoff_1_3_10_then_cap_wakes_hq(self):
        t = self.err_ms
        self.run_at(t + 61_000)
        self.assertEqual(len(self.sends), 1)
        for n, delay in ((2, 3), (3, 10)):
            t += 120_000
            self.move_on()
            self.write_drop(t)  # the resumed turn dropped again
            self.run_at(t + delay * 60_000 - 5_000)
            self.assertEqual(len(self.sends), n - 1, f"attempt {n} is not due before {delay} min")
            self.run_at(t + delay * 60_000 + 1_000)
            self.assertEqual(len(self.sends), n)
            self.assertIn(f"{n}/3", self.sends[-1].reason)
        t += 120_000
        self.move_on()
        self.write_drop(t)
        its = self.items()
        owned, _ = self.run_at(t + 3_600_000 // 2, items=its)
        self.assertEqual((len(self.sends), owned), (3, set()))  # the 4th drop within 2 h: no send, items pass
        self.assertEqual(its[0]["priority"], 1)  # P1 on this very poll, with the reason
        self.assertTrue(its[0]["why"].startswith("auto-resume x3 failed"), its[0]["why"])
        st = hq.load_state()
        self.assertEqual(st["auto_resume"]["T9"]["status"], "exhausted")
        self.assertEqual(hq.auto_resume_view(st, "T9", t + 3_600_000 // 2), "exhausted")
        self.assertIn("auto-resume x3 failed", hq.auto_resume_note(st, "T9"))
        rows = [json.loads(l) for l in hq.ACTIONS_LOG.read_text().splitlines()]
        self.assertEqual(sum(1 for r in rows if r.get("exhausted")), 1)
        self.run_at(t + 3_600_000 // 2 + 120_000)  # the next poll: logged once
        rows = [json.loads(l) for l in hq.ACTIONS_LOG.read_text().splitlines()]
        self.assertEqual(sum(1 for r in rows if r.get("exhausted")), 1)
        self.move_on()  # 2 h after the third resume (sent at t - 120 s + 10 min) the window is empty again
        t2 = t - 120_000 + 10 * 60_000 + 2 * 3_600_000 + 60_000
        self.write_drop(t2)
        self.run_at(t2 + 61_000)
        self.assertEqual(len(self.sends), 4)

    def test_network_down_waits_without_an_attempt_then_wakes_after_30_min(self):
        self.net = False
        owned, probes = self.run_at(self.err_ms + 61_000)
        self.assertEqual((self.sends, len(probes)), ([], 1))
        self.assertEqual(owned, {self.items()[0]["key"]})
        e = self.entry()
        self.assertEqual((e["status"], e.get("sent")), ("net_wait", []))
        self.assertIn("unreachable since", hq.auto_resume_note(hq.load_state(), "T9"))
        later = self.err_ms + 61_000 + 31 * 60_000
        owned, _ = self.run_at(later)
        self.assertEqual(owned, set())  # 30 min down: the item reaches HQ again
        self.assertEqual(hq.auto_resume_view(hq.load_state(), "T9", later), "net_down")
        self.net = True
        self.run_at(later + 120_000)
        self.assertEqual(len(self.sends), 1)
        self.assertIn("1/3", self.sends[0].reason)  # the waiting polls counted nothing
        self.assertIsNone(self.entry()["net_since"])  # a later outage starts its own 30 min

    def test_a_usage_limit_is_never_resumed(self):
        self.write_drop(self.err_ms)  # replace the transcript by a limit turn
        self.tx.write_text(json.dumps(_api_err("You've hit your limit · resets 5pm", error="rate_limit")) + "\n")
        owned, probes = self.run_at(self.err_ms + 600_000)
        self.assertEqual((self.sends, probes, owned), ([], [], set()))
        self.assertNotIn("T9", hq.load_state().get("auto_resume") or {})
        self.write_drop(self.err_ms)  # a drop record, but the screen shows the limit banner
        self.screen = SCREEN_IDLE_CLAUDE + ["⏺ You've hit your limit · resets 5pm (UTC)"]
        owned, _ = self.run_at(self.err_ms + 600_000)
        self.assertEqual((self.sends, owned), ([], set()))
        self.assertEqual(self.entry()["status"], "released")
        self.run_at(self.err_ms + 720_000)  # the same drop is not retried every poll
        rows = [json.loads(l) for l in hq.ACTIONS_LOG.read_text().splitlines()]
        self.assertEqual(sum(1 for r in rows if r.get("skipped")), 1)

    def test_no_second_nudge_after_an_hq_send(self):
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime((self.err_ms + 30_000) / 1000))
        hq.ACTIONS_LOG.write_text(json.dumps({"ts": ts, "action": "send", "terminal": self.H, "delivered": "queued",
                                              "text": "[from OpenHQ] The network dropped. Continue T9.",
                                              "reason": "T9 stalled"}) + "\n")
        owned, probes = self.run_at(self.err_ms + 90_000)
        self.assertEqual((self.sends, probes), ([], []))
        self.assertEqual((owned, self.entry()["status"]), ({self.items()[0]["key"]}, "hq_nudged"))
        self.assertFalse(hq.hq_sent_since("term_other", self.err_ms))
        own = {"ts": ts, "action": "send", "terminal": self.H, "delivered": "yes", "text": hq.AUTO_RESUME_TEXT,
               "reason": "auto-resume after API drop (T9, 1/3)"}
        refused = {**own, "reason": "T9 stalled", "refused": "the agent is mid-turn"}
        hq.ACTIONS_LOG.write_text(json.dumps(own) + "\n" + json.dumps(refused) + "\n")
        self.assertFalse(hq.hq_sent_since(self.H, self.err_ms))  # its own sends and refusals typed no HQ nudge

    def test_an_exhausted_task_is_released_when_its_transcript_moves_on(self):
        with hq.locked_state() as st:
            st["auto_resume"] = {"T9": {"status": "exhausted", "sent": [self.err_ms] * 3, "touched_ms": self.err_ms}}
        self.move_on()
        self.run_at(self.err_ms + 120_000)
        self.assertEqual(self.entry()["status"], "released")
        self.assertEqual(hq.auto_resume_note(hq.load_state(), "T9"), "")  # no stale «x3 failed» on a later stall

    def test_a_refusal_is_not_an_attempt_and_is_not_retried(self):
        self.result = (2, {"ok": False, "refused": "ESCALATE: policy for web-app is 'approve'"})
        owned, _ = self.run_at(self.err_ms + 61_000)
        self.assertEqual((len(self.sends), owned), (1, set()))
        e = self.entry()
        self.assertEqual((e["status"], e["sent"]), ("released", []))
        self.run_at(self.err_ms + 181_000)
        self.assertEqual(len(self.sends), 1)

    def test_do_send_runs_the_quiet_guard_after_the_other_gates(self):
        seen = []

        def guard(screen, agent):
            seen.append((screen, agent))
            return "auto-resume: the drop is no longer the session's last record"
        args = SimpleNamespace(terminal="term_x", text="go on", enter=True, interrupt=False, force=False,
                               user_asked=False, reason="t", confirm_s=0, quiet_refusal=True, quiet_guard=guard)
        live = mock.MagicMock()
        live.return_value.screen.return_value = {"tail": ["❯"], "draft": None}
        with mock.patch.object(hq, "locate", return_value=({"handle": "term_x"}, {"repo": "web-app"}, {"state": "done"})), \
                mock.patch.object(hq, "LiveSource", live), mock.patch.object(hq, "policy_for", return_value={}), \
                mock.patch.object(hq, "preflight", return_value=None), \
                mock.patch.object(hq, "fresh_session_refusal", return_value=None), mock.patch.object(hq, "DRY_RUN", True):
            code, payload = hq.do_send(args)
        self.assertEqual((code, payload["refused"]), (2, "auto-resume: the drop is no longer the session's last record"))
        self.assertEqual(seen, [({"tail": ["❯"], "draft": None}, {"state": "done"})])
        with mock.patch.object(hq, "locate", return_value=({"handle": "term_x"}, {"repo": "web-app"}, {"state": "done"})), \
                mock.patch.object(hq, "LiveSource", live), mock.patch.object(hq, "policy_for", return_value={}), \
                mock.patch.object(hq, "preflight", return_value="the agent is mid-turn; wait for it"), \
                mock.patch.object(hq, "fresh_session_refusal", return_value=None), mock.patch.object(hq, "DRY_RUN", True):
            code, payload = hq.do_send(args)
        self.assertEqual((code, len(seen)), (2, 1))  # an earlier refusal: the guard is not asked

    def test_only_running_claude_task_panes(self):
        base = hq.load_state()["tasks"]["T9"]
        for patch in ({"status": "done"}, {"agent": "codex"}, {"dry_run": True}):
            with hq.locked_state() as st:
                st["tasks"]["T9"] = {**base, **patch}
            owned, _ = self.run_at(self.err_ms + 61_000)
            self.assertEqual((self.sends, owned), ([], set()), patch)
        with hq.locked_state() as st:
            st["tasks"]["T9"] = base
        hq_chat = [{"kind": "turn_failed", "key": "turn_failed:tab-9:leaf-9:1", "handle": "term_hq"}]  # no task
        self.assertEqual(self.run_at(self.err_ms + 61_000, items=hq_chat)[0], set())
        lost = [{"kind": "turn_failed", "key": f"turn_failed:wt::/w/x:T9@lost-{self.err_ms}-1", "handle": self.H}]
        self.assertEqual(self.run_at(self.err_ms + 61_000, items=lost)[0], set())
        self.assertEqual(self.sends, [])


class AutoResumeScreen(unittest.TestCase):
    """The real send gate on a pane after a drop: the pass's exact arguments pass preflight (the status bar's
    «resets in 3h» is no limit line, no dialog); an `approve` repo needs the task's user_asked."""

    def gate(self, user_asked, pol):
        tail = SCREEN_AFTER_DROP
        a = SimpleNamespace(terminal="term_x", text=hq.AUTO_RESUME_TEXT, enter=True, interrupt=False, force=False,
                               user_asked=user_asked, for_kind="turn_failed", reason="auto-resume after API drop",
                               confirm_s=3, no_render_retry=False, quiet_refusal=True)
        self.assertFalse(hq.dialog_open(hq.nonblank(tail)))
        self.assertFalse(any(hq.USAGE_LIMIT_RE.search(ln) for ln in tail))
        return hq.preflight(a, {"connected": True, "writable": True, "lastOutputAt": 0},
                            {"state": "done", "agentType": "claude"}, {"tail": tail, "draft": None}, pol)

    def test_the_real_post_drop_screen_passes_the_send_gate(self):
        approve = {"autonomy": "approve", "continue": ["ci_failed"], "escalate": None, "repo": "web-app"}
        self.assertIsNone(self.gate(True, approve))
        self.assertIsNone(self.gate(False, {"autonomy": "full", "escalate": None, "repo": "web-app"}))
        self.assertIn("approve", self.gate(False, approve))
        self.assertIsNone(self.gate(False, {**approve, "continue": ["turn_failed"]}))


class AutoResumeCollect(unittest.TestCase):
    """collect hides a failed task turn the watcher's auto-resume owns, and raises it as P1 once the cap is
    spent (so a snapshot HQ takes for another reason does not nudge on top of the watcher)."""

    def snap(self, auto=None):
        data = copy.deepcopy(FIXTURE)
        wt = next(w for w in data["worktrees"] if w["displayName"] == "Checkout flow redesign")
        agent = next(a for a in wt["agents"] if a["state"] == "done")
        agent.update(prompt="[from OpenHQ] Task T7: read ~/b/T7.md and do it.", outcome="failure",
                     lastAssistantMessage="API Error: Connection lost mid-response. The response above may be incomplete.")
        state = {"baseline_ms": 0, "tasks": {"T7": {"id": "T7", "title": "x", "status": "running", "shape": "ship",
                                                    "created_ms": 0,
                                                    "worktree_id": wt["worktreeId"]}}}
        if auto:
            state["auto_resume"] = {"T7": {**auto, "touched_ms": NOW - 60_000}}
        with mock.patch.object(hq, "usage_limit_line", return_value=None):
            return items(snapshot(data, state=state), "turn_failed")

    def test_owned_hidden_exhausted_p1_stale_back(self):
        (plain,) = self.snap()
        self.assertEqual((plain["priority"], plain["why"]), (2, "turn ended with outcome 'failure'"))
        for st in ("pending", "sent", "net_wait", "hq_nudged"):
            self.assertEqual(self.snap({"status": st, "net_since": NOW - 60_000}), [], st)
        (ex,) = self.snap({"status": "exhausted", "sent": [1, 2, 3], "text": "API Error: Connection lost"})
        self.assertEqual(ex["priority"], 1)
        self.assertTrue(ex["why"].startswith("auto-resume x3 failed"), ex["why"])
        (back,) = self.snap({"status": "net_wait", "net_since": NOW - 31 * 60_000})
        self.assertIn("unreachable since", back["why"])
        self.assertEqual(len(self.snap({"status": "released"})), 1)
        self.assertIsNone(hq.item_task_id(plain))  # the pass maps it by the agent row's task (collect's handle map)

    def test_exhausted_is_released_once_the_session_moves_on(self):
        st = {"auto_resume": {"T7": {"status": "exhausted", "sent": [1, 2, 3], "touched_ms": NOW}}}
        self.assertEqual(hq.auto_resume_view(st, "T7", NOW), "exhausted")
        self.assertEqual(hq.auto_resume_note({"auto_resume": {}}, "T7"), "")


def dt_iso(ms: int) -> str:
    import datetime as _dt
    return _dt.datetime.fromtimestamp(ms / 1000, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


if __name__ == "__main__":
    unittest.main()


class PrCommentTest(unittest.TestCase):
    """pr_comment_poll: silent baseline, grouping per PR, own/bot/CHANGES_REQUESTED comments skipped."""

    @staticmethod
    def c(cid, login, at="2026-10-21T10:00:00Z", text="please rename this", review_state=None):
        n = {"id": cid, "createdAt": at, "url": f"https://x/{cid}", "bodyText": text, "author": {"login": login}}
        if review_state:
            n["pullRequestReview"] = {"state": review_state}
        return n

    def inbox(self, comments=(), threads=(), reviews=(), with_fields=True):
        pr = {"number": 7, "title": "feat: x", "url": "https://x/pr/7", "repository": {"nameWithOwner": "o/r"}}
        if with_fields:
            pr.update(comments={"nodes": list(comments)}, reviews={"nodes": list(reviews)},
                      reviewThreads={"nodes": [{"comments": {"nodes": list(threads)}}]})
        return {"viewer": {"login": "me"}, "authored": {"nodes": [pr]}}

    def test_old_cache_without_comment_fields_neither_baselines_nor_emits(self):
        self.assertIsNone(hq.pr_comment_poll(self.inbox(with_fields=False), {}, 1000, "2026-10-21"))

    def test_first_poll_is_a_silent_baseline_then_new_comments_group_per_pr(self):
        first = hq.pr_comment_poll(self.inbox([self.c("a", "jo")]), {}, 1000, "2026-10-21")
        self.assertEqual(first["pending"], [])
        self.assertIn("a", first["seen"])
        nxt = hq.pr_comment_poll(self.inbox([self.c("a", "jo"), self.c("b", "jo"), self.c("c", "tim"),
                                             self.c("d", "me")]), first, 2000, "2026-10-21")
        items = [i for i in nxt["pending"] if i["kind"] == "pr_comment"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["evidence"]["authors"], ["jo", "tim"])
        self.assertEqual(len(items[0]["evidence"]["comments"]), 2)
        self.assertTrue(items[0]["turn"].startswith("o/r#7:"))

    def test_changes_requested_thread_comments_and_bots_are_skipped_coderabbit_once_a_day(self):
        base = hq.pr_comment_poll(self.inbox(), {}, 1000, "2026-10-21")
        nxt = hq.pr_comment_poll(self.inbox(comments=[self.c("r1", "coderabbitai")],
                                            threads=[self.c("t1", "jo", review_state="CHANGES_REQUESTED"),
                                                     self.c("t2", "dependabot[bot]")]), base, 2000, "2026-10-21")
        kinds = [i["kind"] for i in nxt["pending"]]
        self.assertEqual(kinds, ["pr_bot_review"])
        again = hq.pr_comment_poll(self.inbox(comments=[self.c("r1", "coderabbitai"), self.c("r2", "coderabbitai")]),
                                   nxt, 3000, "2026-10-21")
        self.assertEqual([i["kind"] for i in again["pending"]], ["pr_bot_review"])


    def test_claude_review_findings_wake_once_and_claude_answers_are_skipped(self):
        # GraphQL gives bot logins without "[bot]": findings come from github-actions, @claude answers from claude.
        base = hq.pr_comment_poll(self.inbox(), {}, 1000, "2026-10-29")
        nxt = hq.pr_comment_poll(self.inbox(comments=[self.c("s1", "github-actions", text="Reviewer guide"),
                                                      self.c("a1", "claude"), self.c("a2", "claude[bot]")],
                                            threads=[self.c("f1", "github-actions", text="Blocks merge: x")]),
                                 base, 2000, "2026-10-29")
        self.assertEqual([i["kind"] for i in nxt["pending"]], ["pr_bot_review"])
        self.assertIn("github-actions review threads", nxt["pending"][0]["why"])
        only_claude = hq.pr_comment_poll(self.inbox(comments=[self.c("a3", "claude")]), base, 2000, "2026-10-29")
        self.assertEqual(only_claude["pending"], [])

    def test_open_threads_alias_does_not_feed_pr_comment_poll(self):
        base = hq.pr_comment_poll(self.inbox(), {}, 1000, "2026-11-02")
        inbox = self.inbox()
        inbox["authored"]["nodes"][0]["openThreads"] = {"nodes": [_thread("T1", "rev-bot")]}
        self.assertEqual(hq.pr_comment_poll(inbox, base, 2000, "2026-11-02")["pending"], [])

class SkillDocGuard(unittest.TestCase):
    """The skill text drifts silently while hq.py is tested: every item kind needs a routing row, and the
    always-loaded SKILL.md stays small (details belong in references/)."""

    SKILL = Path(hq.__file__).resolve().parents[1] / "SKILL.md"

    def test_priority_and_label_cover_the_same_kinds(self):
        self.assertEqual(set(hq.PRIORITY), set(hq.LABEL))

    ROUTING_MD_ONLY = {"schedule_result", "rule_verdict_due", "usage_limit", "login_wall", "task_paused", "schedule_paused",
                       "open_threads", "unhandled", "start_failed", "landed_off_branch",
                       "peer_silent", "result_undelivered", "model_mismatch", "orca_restart_orphans",
                       "task_stalled"}  # SKILL.md has a byte budget; these kinds have their rows in routing.md

    def test_every_kind_has_a_row_in_the_routing_table(self):
        text = self.SKILL.read_text()
        missing = sorted(k for k in (set(hq.PRIORITY) | set(hq.LABEL)) - self.ROUTING_MD_ONLY
                         if f"`{k}`" not in text)
        self.assertEqual(missing, [], f"kinds without a routing row in SKILL.md: {missing}")
        routing = (self.SKILL.parent / "references" / "routing.md").read_text()
        self.assertEqual(sorted(k for k in self.ROUTING_MD_ONLY if f"| `{k}`" not in routing), [],
                         "kinds routed only in references/routing.md need a row there")

    def test_skill_md_stays_under_its_size_budget(self):
        self.assertLessEqual(self.SKILL.stat().st_size, 16_384, "move details into references/ instead of appending")

    def test_routing_md_carries_the_retro_rows(self):
        text = (self.SKILL.parent / "references" / "routing.md").read_text()
        for needle in ("`peer_silent`", "hq.py wait add --peer", "start --shape review --pr", "`[act_and_report]`",
                       '"$(pbpaste)" > ~/.config/secrets/', "--key <topic>-rest",
                       "Review-bot cap", "Engine changes", "--decision N",
                       "HQ does not execute work itself", "quiet reproduce-and-fix", "One-way doors still ask",
                       "`routed:<key>`", "**Fallback:**", "`retro_due`", "## Agent permissions"):
            self.assertIn(needle, text)


class RuleVerdicts(TempState):
    """`note --rule` + `note --verdict --about` feed `rule-changes`, the weekly retro's list of unproven rules."""

    def _run(self, fn, **kw):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            fn(SimpleNamespace(**kw))
        return buf.getvalue()

    def test_rule_without_verdict_is_open_until_a_verdict_names_it(self):
        out = self._run(hq.cmd_note, text="Assign QA after review", repo="web-app", at=None, supersedes=None,
                        rule=True, verdict=None, about=None)
        rid = json.loads(out)["id"]
        self._run(hq.cmd_note, text="Rule: legacy style rule", repo=None, at=None, supersedes=None,
                  rule=False, verdict=None, about=None)
        self._run(hq.cmd_note, text="plain decision", repo=None, at=None, supersedes=None,
                  rule=False, verdict=None, about=None)
        rows = json.loads(self._run(hq.cmd_rule_changes, since="7d", open=True, json=True))
        self.assertEqual(len(rows), 2)  # the --rule note and the legacy "Rule:" note, not the plain one
        self._run(hq.cmd_note, text=None, repo=None, at=None, supersedes=None, rule=False, verdict="helped", about=rid)
        rows = json.loads(self._run(hq.cmd_rule_changes, since="7d", open=True, json=True))
        self.assertEqual([r["text"] for r in rows], ["Rule: legacy style rule"])

    def test_verdict_needs_a_known_rule_id(self):
        with self.assertRaises(SystemExit):
            self._run(hq.cmd_note, text=None, repo=None, at=None, supersedes=None, rule=False,
                      verdict="hurt", about="nffffff")


REVIEW_PR = "acme/web-app#4410"


class ReviewShape(TempState):
    """two of six colleague reviews went through the Agent tool, without a report and
    with assignee changes nobody asked for. One path now: `start --shape review`."""

    def review_task(self, reviews, me="me", ended=NOW - 60_000, report=120, read=True):
        data, state, wt, _ = with_task("Posted.\nHQ-RESULT: done — approved, 2 non-blocking", shape="review",
                                       deliver="review", pr_ref=REVIEW_PR, ended=ended, created=ended - 600_000)
        data["inbox"] = {"viewer": {"login": me}}
        data["reviews"] = {REVIEW_PR: {"reviews": reviews}} if read else {REVIEW_PR: {"error": "HTTP 502"}}
        data["reports"] = {"T1": report} if report else {}
        return [i for i in items(snapshot(data, state=state)) if i["kind"].startswith("task_")]

    def test_brief_runs_the_pr_review_skill_writes_the_report_and_touches_nothing_else(self):
        t = {"id": "T7", "title": "Review #4410", "task": "Review it.", "done": "posted", "shape": "review",
             "deliver": "review", "pr_ref": REVIEW_PR, "repo": "web-app"}
        pol = {"repo": {"web-app": {"brief": "web-app conventions: implement per /flow-feat-make"}}}
        with mock.patch.object(hq, "load_policy", return_value=pol):
            b = hq.task_brief(t)
            delta = hq.task_brief({**t, "delta": True})
        self.assertIn(f"Invoke the `code-review` skill with the Skill tool, args `{REVIEW_PR}`", b)
        self.assertIn("Do not post anything", b)  # posting is opt-in: policy [github] post_reviews
        with mock.patch.object(hq, "load_policy", return_value={"github": {"post_reviews": True, "review_skill": "my-review"}}):
            posted = hq.task_brief(t)
        self.assertIn("`my-review` skill", posted)
        self.assertIn("gh pr review", posted)
        self.assertIn(str(hq.REPORTS_DIR / "T7.md"), b)
        self.assertIn("no assignee, reviewer or label changes", b)
        self.assertNotIn("flow-feat-make", b)  # shipping conventions are not a reviewer's job
        self.assertIn(f"args `{REVIEW_PR} re-review`", delta)

    def test_done_needs_the_report_and_a_review_from_the_owner_after_the_start(self):
        after = hq.iso_utc(NOW - 120_000)
        self.assertEqual([i["kind"] for i in self.review_task([{"login": "me", "state": "APPROVED", "at": after}])],
                         ["task_done"])
        got = self.review_task([{"login": "me", "state": "APPROVED", "at": after}], report=0)
        self.assertEqual([i["kind"] for i in got], ["task_unmet"])
        self.assertIn("report", got[0]["why"])
        before = hq.iso_utc(NOW - 3_600_000)
        for reviews in ([{"login": "me", "state": "APPROVED", "at": before}],      # an older review of ours
                        [{"login": "sam", "state": "APPROVED", "at": after}],  # someone else's
                        [{"login": "me", "state": "PENDING", "at": after}]):       # a draft review
            self.assertEqual([i["kind"] for i in self.review_task(reviews)], ["task_progress"], reviews)
            got = self.review_task(reviews, ended=NOW - 30 * 60_000)
            self.assertEqual([i["kind"] for i in got], ["task_unmet"], reviews)
            self.assertIn("posted no review", got[0]["why"])
        got = self.review_task([], ended=NOW - 30 * 60_000, read=False)  # HQ's read failed: no P1 for the worker
        self.assertEqual([i["kind"] for i in got], ["task_progress"])

    def test_start_review_needs_a_pr_and_defaults_task_and_done(self):
        wt = next(w for w in FIXTURE["worktrees"] if w["displayName"] == "Checkout flow redesign")
        base = dict(worktree_id=wt["worktreeId"], repo_id=None, name=None, shape="review", deliver=None,
                    title="Review #4410", task=None, done=None, agent="claude", user_asked=True, for_kind=None,
                    decision=None, from_scout=None, pr=REVIEW_PR, delta=False)
        with mock.patch.object(hq, "DRY_RUN", True), mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture(FIXTURE)):
            out = json.loads(io_capture(lambda: hq.cmd_start(SimpleNamespace(**base))))
            with self.assertRaises(SystemExit):
                hq.cmd_start(SimpleNamespace(**{**base, "pr": None}))
            with self.assertRaises(SystemExit):
                hq.cmd_start(SimpleNamespace(**{**base, "shape": "scout", "pr": None}))  # scout still needs --task
        t = hq.load_state()["tasks"][out["task"]]
        self.assertEqual((t["shape"], t["deliver"], t["pr_ref"]), ("review", "review", REVIEW_PR))
        self.assertIn("code-review", (self.tmp / "briefs" / f"{out['task']}.md").read_text())
        self.assertEqual(hq.valid_pr_ref(REVIEW_PR), REVIEW_PR)
        with self.assertRaises(Exception):
            hq.valid_pr_ref("4410")


def _peer_transcript(path, records):
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return str(path)


class PeerSilent(TempState):
    """a peer session died mid-response and HQ did not notice for 4 h."""

    def setUp(self):
        super().setUp()
        hq._clock["now"] = NOW

    def wait(self, peer="api-fe", what="send the cost breakdown", minutes=None):
        return json.loads(io_capture(lambda: hq.cmd_wait(SimpleNamespace(
            op="add", peer=peer, what=what, minutes=minutes, repo=None, id=None, note=None, all=False))))["id"]

    def test_a_quiet_peer_is_p2_after_the_threshold_with_the_ask(self):
        self.wait()
        state = hq.load_state()
        data = copy.deepcopy(FIXTURE)
        self.assertFalse(items(snapshot(data, state=copy.deepcopy(state)), "peer_silent"))
        data["now_ms"] = NOW + 46 * 60_000
        got = items(snapshot(data, state=copy.deepcopy(state)), "peer_silent")
        self.assertEqual([(i["priority"], i["worktree_id"]) for i in got], [(2, "peer:api-fe")])
        self.assertIn("cost breakdown", got[0]["why"])
        data["now_ms"] = NOW + 31 * 60_000
        self.assertTrue(items(snapshot(data, state=copy.deepcopy(state), policy={"peers": {"silent_min": 30}}),
                              "peer_silent"))  # the threshold is a policy value

    def test_a_reply_in_hq_transcript_closes_the_wait(self):
        self.wait()
        state = hq.load_state()
        later = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime((NOW + 5 * 60_000) / 1000))
        older = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime((NOW - 5 * 60_000) / 1000))
        grep = {"type": "user", "timestamp": later, "message": {"content": [{"type": "tool_result", "content":
                '<cross-session-message from="uds:/x.sock" from-name="api-fe">'}]}}
        state["hq_context"] = {"transcript": _peer_transcript(self.tmp / "t.jsonl", [
            {"type": "user", "timestamp": older, "origin": {"kind": "peer", "name": "api-fe"}}, grep])}
        data = copy.deepcopy(FIXTURE)
        data["now_ms"] = NOW + 50 * 60_000
        snap = snapshot(data, state=copy.deepcopy(state))  # an old message and a grep result are not replies
        self.assertTrue(items(snap, "peer_silent"))
        self.assertFalse(snap["_updates"]["waits_close"])
        state["hq_context"]["transcript"] = _peer_transcript(self.tmp / "t.jsonl", [
            {"type": "queue-operation", "operation": "enqueue", "timestamp": later,
             "content": '<cross-session-message from="uds:/x.sock" from-name="api-fe" from-mode="bypass">'
                        "\nDone: here is the breakdown"}])
        snap = snapshot(data, state=state)
        self.assertFalse(items(snap, "peer_silent"))
        self.assertEqual(state["waits"]["1"]["status"], "done")
        self.assertIn("answered", state["waits"]["1"]["note"])

    def test_wait_close_by_peer_and_recall_lists_open_waits(self):
        self.wait()
        self.wait(peer="mobile-app-12", what="rebase #80")
        out = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True)))
        self.assertIn("## Asks HQ waits on (2;", out)
        self.assertIn("W2 mobile-app-12", out)
        io_capture(lambda: hq.cmd_wait(SimpleNamespace(op="close", peer="MOBILE-APP-12", id=None, note="answered",
                                                       what=None, minutes=None, repo=None, all=False)))
        rows = json.loads(io_capture(lambda: hq.cmd_wait(SimpleNamespace(op="list", all=False))))
        self.assertEqual([r["peer"] for r in rows], ["api-fe"])

    def test_a_task_waiting_on_its_watch_too_long_is_peer_silent(self):
        msg = "Pushed, monitoring until CI completes."
        data, state, _, _ = with_task(msg)
        self.assertFalse(items(snapshot(data, state=copy.deepcopy(state)), "peer_silent"))
        data, state, _, _ = with_task(msg, ended=NOW - 50 * 60_000, created=NOW - 60 * 60_000)
        snap = snapshot(data, state=state)
        self.assertEqual(len(items(snap, "task_progress")), 1)
        got = items(snap, "peer_silent")
        self.assertEqual([i["priority"] for i in got], [2])
        self.assertIn("T1 has waited on its background watch for 50 min", got[0]["why"])


class TwoWayDoors(TempState):
    """one stated default instead of seven one-off corrections."""

    @unittest.skipUnless(TEMPLATE_POLICY.exists(), "kit checkout only")
    def test_policy_lists_what_hq_does_and_what_it_never_does_alone(self):
        import tomllib
        doors = tomllib.loads(TEMPLATE_POLICY.read_text())["act_and_report"]
        act, never = " ".join(doors["act"]).lower(), " ".join(doors["never"]).lower()
        for needle in ("paid check", "auto-cleanup", "gh pr edit"):
            self.assertIn(needle, act)
        for needle in ("merging", "migration", "infra", "customer", "$1"):
            self.assertIn(needle, never)

    def test_recall_carries_the_rule(self):
        pol = {"act_and_report": {"act": ["paid checks up to ~$1"], "never": ["web-app merges"]}}
        with mock.patch.object(hq, "load_policy", return_value=pol):
            out = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True)))
        self.assertIn("## Two-way doors", out)
        self.assertIn("- never without the owner's go: web-app merges", out)

    @unittest.skipUnless(TEMPLATE_POLICY.exists(), "kit checkout only")
    def test_template_policy_parses_and_defaults_are_safe(self):
        import tomllib
        pol = tomllib.loads(TEMPLATE_POLICY.read_text())
        p = hq.policy_for("any-repo", pol)
        self.assertEqual((p["autonomy"], p["agent_bypass"]), ("approve", False))
        self.assertFalse(pol["auto_cleanup"]["enabled"])
        self.assertEqual(pol["owner"]["language"], "en")


PILOT_V1 = """updated: 2026-10-25 19:05
running: 0 (security-deps-oct: #109 merged, main CI 40215095837 green incl. deploy)
blocked: none
needs_owner: none
shipped_since_last: PR #113 merged 60272765 (CLAUDE.md «Project lead», docs-only: no CI/deploy by design)
memory_changes: +1 (orca-orchestration-lead-gotchas.md); 5 files flagged for review in dossier
next: close the remaining critical/high alerts
"""


def card(hours_ago=1.0, **fields):
    """A v2 status card `hours_ago` before the fixture clock; fields override (None drops a line)."""
    upd = time.strftime("%Y-%m-%d %H:%M", time.localtime(NOW / 1000 - hours_ago * 3600))
    f = {"updated": upd, "state": "active", "needs_owner": "none", "shipped": "none", "running": "0",
         "decided_alone": "none", "spend": "~10k tokens", "next": "finish X", "propose_shared": "none", **fields}
    return "\n".join(f"{k}: {v}" for k, v in f.items() if v is not None) + "\n"


class NoGh(Fixture):
    """A fixture whose GitHub calls fail the test: a --no-pr poll must not make any."""

    def pr_ref(self, ref):
        raise AssertionError(f"gh pr view {ref} on a --no-pr poll")

    def commit(self, slug, sha):
        raise AssertionError(f"gh api commits/{sha} on a --no-pr poll")


class Projects(unittest.TestCase):
    """Project leads' status cards (projects/<repo>.md): parse v1/v2, registry, attention kinds, claim checks."""

    POLICY = {"repo": {"mobile-app": {"truth": "gh:docs-org/mobile-app", "stale_after_h": 10, "domain": "personal"}},
              "adapters": {"github": True}}
    SLUG = "docs-org/mobile-app"

    def setUp(self):
        hq._clock["now"] = NOW

    def tearDown(self):
        hq._clock["now"] = None

    def snap(self, text, src_cls=Fixture, policy=None, state=None, with_pr=True, **extra):
        data = {**copy.deepcopy(FIXTURE), "projects": {"mobile-app": {"text": text, "dossier_mtime_ms": NOW - 3_600_000}},
                **extra}
        hq._clock["now"] = NOW
        state = {} if state is None else state
        snap = hq.collect(src_cls(data), state=state, policy=self.POLICY if policy is None else policy,
                          with_pr=with_pr, with_inbox=False)
        hq.merge_updates(state, snap["_updates"])
        return snap

    def project_items(self, snap, kind=None):
        return [i for i in snap["attention"] if i["kind"].startswith("project_") and (kind is None or i["kind"] == kind)]

    def test_v1_pilot_card_parses_and_normalises(self):
        c = hq.parse_project_status(PILOT_V1)
        self.assertEqual((c["format"], c["state"], c["needs_owner"], c["problems"]), ("v1", "active", None, []))
        self.assertEqual(len(c["shipped"]), 1, "commas inside (…) do not split the claim")
        self.assertEqual((c["shipped"][0]["pr"], c["shipped"][0]["link"]), (113, "#113"))
        self.assertEqual(c["running"]["count"], 0)
        self.assertIsNotNone(c["updated_ms"])
        blocked = hq.parse_project_status(PILOT_V1.replace("blocked: none", "blocked: waiting on Coolify token"))
        self.assertEqual((blocked["state"], blocked["blocked"]), ("blocked", "waiting on Coolify token"))

    def test_v2_card_parses_every_link_form(self):
        c = hq.parse_project_status(card(
            shipped="https://github.com/docs-org/mobile-app/pull/114 ci:green, PR #12; 1a2b3c4d5e",
            running="2 (lint-fix, seo)", state="idle", propose_shared="run biome before push",
            updated="2026-10-11T09:00:00+02:00"))
        self.assertEqual((c["format"], c["state"], c["problems"]), ("v2", "idle", []))
        s = c["shipped"]
        self.assertEqual([(x["slug"], x["pr"], x["sha"]) for x in s],
                         [(self.SLUG, 114, None), (None, 12, None), (None, None, "1a2b3c4d5e")])
        self.assertEqual(s[0]["ci"], "green")
        self.assertEqual(c["running"], {"count": 2, "names": "lint-fix, seo"})
        self.assertEqual(c["propose_shared"], "run biome before push")

    def test_invalid_card_lists_problems_and_raises_one_p2_item(self):
        text = card(updated="yesterday", state="busy", running="a few", next=None)
        c = hq.parse_project_status(text)
        self.assertEqual(len(c["problems"]), 4, c["problems"])  # missing next, updated, state, running
        snap = self.snap(text, with_pr=False)
        its = self.project_items(snap, "project_status_invalid")
        self.assertEqual([i["priority"] for i in its], [2])
        self.assertTrue(its[0]["key"].startswith("project_status_invalid:mobile-app:"))
        again = self.project_items(self.snap(text.replace("spend: ~10k", "spend: ~20k"), with_pr=False),
                                   "project_status_invalid")
        self.assertEqual(again[0]["key"], its[0]["key"], "the same problems keep their key across rewrites")

    def test_needs_owner_is_p1_keyed_by_its_text(self):
        state = {}
        snap = self.snap(card(needs_owner="pay for the burst run? recommend yes, by Friday"), state=state, with_pr=False)
        it = self.project_items(snap, "project_needs_owner")[0]
        self.assertEqual((it["priority"], it["new"], it["workspace"]), (1, True, "project mobile-app"))
        state.setdefault("acked", {})[it["key"]] = NOW  # `ack`
        again = self.snap(card(needs_owner="pay for the burst run? recommend yes, by Friday", spend="x"), state=state,
                          with_pr=False)
        self.assertFalse(self.project_items(again, "project_needs_owner")[0]["new"], "same ask, not raised again")
        other = self.snap(card(needs_owner="drop the old CH table?"), state=state, with_pr=False)
        self.assertTrue(self.project_items(other, "project_needs_owner")[0]["new"])
        self.assertEqual(self.project_items(self.snap(card(), with_pr=False)), [])

    def test_stale_threshold_comes_from_policy(self):
        old = card(hours_ago=12)
        self.assertEqual([i["priority"] for i in self.project_items(self.snap(old, with_pr=False), "project_stale")], [3])
        self.assertEqual(self.project_items(self.snap(card(hours_ago=12, state="idle"), with_pr=False)), [])
        self.assertEqual(self.project_items(self.snap(old, policy={}, with_pr=False)), [], "default 48 h")
        row = self.snap(old, policy={}, with_pr=False)["projects"][0]
        self.assertEqual((row["stale_after_h"], row["truth"], row["age_h"]), (48, None, 12.0))

    def test_shipped_claims_are_checked_on_github(self):
        text = card(shipped=f"#12 ci:green, https://github.com/{self.SLUG}/pull/13, abcdef1, def4567, docs cleanup")
        snap = self.snap(text, pr_refs={f"{self.SLUG}#12": {"state": "MERGED"}, f"{self.SLUG}#13": {"state": "OPEN"}},
                         commits={f"{self.SLUG}@abcdef1": {"found": True, "on_default": True, "branch": "main"},
                                  f"{self.SLUG}@def4567": {"found": True, "on_default": False, "branch": "main"}})
        row = snap["projects"][0]
        self.assertEqual([x["ok"] for x in row["shipped"]], [True, False, True, False, False])
        self.assertIs(row["verified"], False)
        whys = [i["why"] for i in self.project_items(snap, "project_claim_mismatch")]
        self.assertEqual(len(whys), 3)
        self.assertTrue(any("is OPEN" in w for w in whys) and any("not on" in w for w in whys)
                        and any("no link" in w for w in whys), whys)
        self.assertTrue(all(i["priority"] == 2 for i in self.project_items(snap, "project_claim_mismatch")))
        gone = self.snap(card(shipped="deadbee"), commits={})
        self.assertIn("not found", self.project_items(gone, "project_claim_mismatch")[0]["why"])
        ok = self.snap(card(shipped="#12"), pr_refs={f"{self.SLUG}#12": {"state": "MERGED"}})
        self.assertIs(ok["projects"][0]["verified"], True)
        self.assertEqual(self.project_items(ok), [])
        self.assertIsNone(self.snap(card(shipped="#12"), policy={})["projects"][0]["verified"], "no truth repo")

    def test_no_gh_calls_on_a_no_pr_poll_but_cached_verdicts_keep_the_items(self):
        # the cycle re-snapshots with --no-pr (step 3); a decision whose key vanished would show as «already resolved?»
        text, state = card(shipped="#12, #13, no link here"), {}
        refs = {f"{self.SLUG}#12": {"state": "MERGED"}, f"{self.SLUG}#13": {"state": "OPEN"}}
        first = self.snap(text, state=state, pr_refs=refs)
        keys = sorted(i["key"] for i in self.project_items(first, "project_claim_mismatch"))
        self.assertEqual(len(keys), 2)
        again = self.snap(text, src_cls=NoGh, state=state, with_pr=False)
        self.assertEqual(sorted(i["key"] for i in self.project_items(again, "project_claim_mismatch")), keys)
        self.assertIsNone(again["projects"][0]["verified"], "not checked this poll")
        cold = self.snap(card(shipped="#99"), src_cls=NoGh, with_pr=False)
        self.assertEqual((self.project_items(cold), cold["projects"][0]["verified"]), ([], None))
        self.assertEqual(cold["projects"][0]["shipped"][0]["ok"], None)

    def test_confirmed_claims_are_cached(self):
        calls = []

        class Counting(Fixture):
            def pr_ref(self, ref):
                calls.append(ref)
                return super().pr_ref(ref)

        state, refs = {}, {f"{self.SLUG}#12": {"state": "MERGED"}, f"{self.SLUG}#13": {"state": "OPEN"}}
        self.snap(card(shipped="#12, #13"), src_cls=Counting, state=state, pr_refs=refs)
        self.snap(card(shipped="#12, #13"), src_cls=Counting, state=state, pr_refs=refs)
        self.assertEqual(sorted(calls), [f"{self.SLUG}#12", f"{self.SLUG}#13"], "both cached within the TTL")
        calls.clear()
        later = NOW + (hq.PROJECT_VERIFY_TTL_S + 1) * 1000
        data = {**copy.deepcopy(FIXTURE), "pr_refs": refs, "projects": {"mobile-app": {"text": card(shipped="#12, #13")}}}
        hq._clock["now"] = later
        hq.collect(Counting(data), state=state, policy=self.POLICY, with_inbox=False)
        self.assertEqual(calls, [f"{self.SLUG}#13"], "after the TTL only the failed claim is checked again")

    def test_snapshot_has_projects_key_and_old_fixtures_have_none(self):
        self.assertEqual(snapshot()["projects"], None)
        row = self.snap(card(), with_pr=False)["projects"][0]
        for k in ("repo", "format", "state", "updated", "age_h", "needs_owner", "shipped", "running", "next",
                  "dossier_mtime", "problems", "verified"):
            self.assertIn(k, row)
        self.assertIsNotNone(row["dossier_mtime"])

    def test_read_project_files_skips_dossiers_and_notes(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        (d / "mobile-app.md").write_text(card())
        (d / "mobile-app.dossier.md").write_text("# mobile-app\n")
        (d / "mobile-app.deploy-docs-audit-2026-10-25.md").write_text("notes\n")
        (d / "my.repo.md").write_text(card())
        files = hq.read_project_files(d, repos={"my.repo"})
        self.assertEqual(sorted(files), ["mobile-app", "my.repo"])
        self.assertIsNotNone(files["mobile-app"]["dossier_mtime_ms"])
        self.assertIsNone(files["my.repo"]["dossier_mtime_ms"])
        with mock.patch.object(hq, "PROJECTS_DIR", d):
            rows = hq.project_cards({"repo": {"my.repo": {}}})
        self.assertEqual([r["repo"] for r in rows], ["mobile-app", "my.repo"])

    def test_kinds_are_registered(self):
        for k, p in {"project_needs_owner": 1, "project_claim_mismatch": 2, "project_status_invalid": 2,
                     "project_stale": 3}.items():
            self.assertEqual(hq.PRIORITY[k], p)
            self.assertIn(k, hq.LABEL)


class TaskUsage(TempState):
    """task_usage: tokens of a task's worker from its worktree's Claude transcripts, subagents included."""

    def setUp(self):
        super().setUp()
        self.projects = self.tmp / "claude-projects"
        self.patches.append(mock.patch.object(hq, "CLAUDE_PROJECTS", self.projects))
        self.patches[-1].start()
        hq._clock["now"] = NOW

    def tearDown(self):
        hq._clock["now"] = None
        super().tearDown()

    @staticmethod
    def rec(mid, ms, out, cache_read=0, kind="assistant"):
        ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ms / 1000))
        return json.dumps({"type": kind, "timestamp": ts, "message": {"id": mid, "usage": {
            "input_tokens": 1, "output_tokens": out, "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": 2}}}) + "\n"

    def test_sums_deduped_requests_since_the_task_start(self):
        wt = "/Users/<home>/orca/workspaces/mobile-app/lead.v2"
        d = self.projects / re.sub(r"[^a-zA-Z0-9]", "-", wt)
        (d / "s1" / "subagents").mkdir(parents=True)
        start = NOW - 3_600_000
        main = d / "s1.jsonl"
        main.write_text(self.rec("m0", start - 1000, 999)  # before the task: not counted
                        + json.dumps({"type": "user", "message": {"content": "go"}}) + "\n"
                        + self.rec("m1", start + 1000, 5, 100) + self.rec("m1", start + 1001, 7, 100)  # one request
                        + self.rec("m2", start + 2000, 3, 50))
        (d / "s1" / "subagents" / "agent-a.jsonl").write_text(self.rec("s1", start + 3000, 11, 10))
        old = d / "old.jsonl"
        old.write_text(self.rec("z", start - 99_000_000, 1000))
        os.utime(old, (start / 1000 - 3600, start / 1000 - 3600))  # untouched since the start: skipped
        task = {"id": "T9", "created_ms": start, "worktree_id": f"repo-1::{wt}"}
        u = hq.task_usage(task)
        self.assertEqual((u["output_tokens"], u["cache_read_input_tokens"], u["requests"], u["files"]),
                         (7 + 3 + 11, 100 + 50 + 10, 3, 2))
        self.assertEqual(u["input_tokens"], 3)
        self.assertEqual(u["cache_creation_input_tokens"], 6)
        # appended later: only the new tail is read (cached by size/mtime), and the totals grow
        with main.open("a") as fh:
            fh.write(self.rec("m3", start + 4000, 20))
        cache = json.loads((self.tmp / "usage_cache.json").read_text())
        self.assertTrue(any(k.startswith("T9|") for k in cache))
        self.assertEqual(hq.task_usage(task)["output_tokens"], 41)
        self.assertEqual(hq.task_usage(task)["requests"], 4)
        self.assertIsNone(hq.task_usage({"id": "T10", "created_ms": start, "worktree_id": "repo-1::/nowhere"}))

    def test_task_usage_command_prints_it(self):
        import io
        from contextlib import redirect_stdout
        (self.tmp / "state.json").write_text(json.dumps({"tasks": {"T9": {"id": "T9", "status": "running",
                                                                           "created_ms": NOW,
                                                                           "worktree_id": "r::/nowhere"}}}))
        buf = io.StringIO()
        with redirect_stdout(buf):
            hq.cmd_task(SimpleNamespace(op="usage", id="T9"))
        self.assertEqual(json.loads(buf.getvalue()), {"id": "T9", "status": "running", "usage": None})


# ---------------------------------------------------------------- monitor

class FakeRun:
    """hq.run stand-in: the first rule whose prefix matches the command answers; unknown commands fail the test."""

    def __init__(self, rules):
        self.rules, self.calls = list(rules), []

    def __call__(self, cmd, timeout=30, cwd=None, input=None):
        self.calls.append(list(cmd))
        for prefix, answer in self.rules:
            if list(cmd[:len(prefix)]) == list(prefix):
                return answer(cmd) if callable(answer) else answer
        raise AssertionError(f"unexpected command {cmd}")


def mon_ctx(prev=None, conf=None, now=None, state_checks=None):
    return {"now": now or NOW, "prev": prev or {}, "conf": conf or hq.monitor_conf({}), "cache": {},
            "state_checks": state_checks or {}}


GH_ORG = "docs-org"  # the [monitor] github_org of these tests


def gh_rules(repos_org, repos_mine, alerts_on=(), severities=None, org=None, sa=None, summary=None, budgets=None):
    """FakeRun rules for the GitHub checks."""
    sev = severities or {}

    def api(cmd):
        path = next(a for a in cmd[2:] if not a.startswith("-"))
        if cmd[2] == "-i":
            repo = cmd[3].split("/")[1] + "/" + cmd[3].split("/")[2]
            return (0, "HTTP/2.0 204 No Content\n\n", "") if repo in alerts_on else \
                (1, "HTTP/2.0 404 Not Found\n\n{}", "gh: Not Found (HTTP 404)")
        if "/dependabot/alerts" in path:
            return 0, json.dumps(sev.get(path.split("/dependabot")[0].removeprefix("repos/"), [])), ""
        if path.endswith("/billing/usage/summary"):
            return 0, json.dumps(summary or {}), ""
        if path.endswith("/billing/budgets"):
            return 0, json.dumps({"budgets": budgets or []}), ""
        if path == f"orgs/{GH_ORG}":
            return 0, json.dumps(org or {}), ""
        if path.startswith("repos/"):
            return 0, json.dumps((sa or {}).get(path.removeprefix("repos/"))) if (sa or {}).get(path.removeprefix("repos/")) else "\n", ""
        raise AssertionError(cmd)
    return [(["gh", "repo", "list", GH_ORG], (0, json.dumps(repos_org), "")),
            (["gh", "repo", "list", "--no-archived"], (0, json.dumps(repos_mine), "")),
            (["gh", "api"], api)]


def _repo(name, days_ago, private=True, fork=False):
    return {"nameWithOwner": name, "pushedAt": hq.iso_utc(NOW - days_ago * 86_400_000), "isFork": fork,
            "visibility": "PRIVATE" if private else "PUBLIC"}


ORG_REPOS = [_repo("docs-org/mobile-app", 1), _repo("docs-org/worker", 60), _repo("docs-org/rss", 400)]
MY_REPOS = [_repo("me/scribe", 2, private=False), _repo("me/fork", 1, fork=True), _repo("me/ai-digest", 1)]




class MonitorRun(TempState):
    """The digest: isolation, silencing, once/repeat rules, the local schedules, recall and the CLI."""

    def setUp(self):
        super().setUp()
        self.calls = []
        self.funcs = {"a": self.check_a, "b": self.check_b, "boom": self.check_boom}
        for p in (mock.patch.dict(hq.MONITOR_FUNCS, self.funcs), mock.patch.object(hq, "monitor_online", return_value=True),
                  mock.patch.object(hq, "load_policy", return_value={}), mock.patch.object(hq, "DRY_RUN", False)):
            self.patches.append(p)
            p.start()
        self.a_level = "insight"

    def tearDown(self):
        hq._clock["now"] = None
        super().tearDown()

    def check_a(self, ctx):
        self.calls.append("a")
        return [hq.finding("a", self.a_level, "a:1", "disk A is fine", once=self.a_level == "action")], {"n": 1}

    def check_b(self, ctx):
        self.calls.append("b")
        import fcntl
        with open(hq.STATE_DIR / "state.lock", "w") as lock:  # the state lock is free while a check runs
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return [hq.finding("b", "insight", "b:1", f"B says {ctx['prev'].get('n', 0)}")], {"n": ctx["prev"].get("n", 0) + 1}

    def check_boom(self, ctx):
        raise RuntimeError("gh: HTTP 502")

    def test_one_failing_check_is_an_insight_and_the_others_still_run(self):
        res = hq.monitor_run({}, NOW, {}, ["a", "b", "boom"])
        self.assertEqual(sorted(self.calls), ["a", "b"])
        self.assertEqual(res["actions"], [])
        self.assertIn("INSIGHT [boom] monitor check boom failed: RuntimeError: gh: HTTP 502", res["insights"])
        self.assertTrue(res["lines"][0].startswith("MONITOR ") and "0 action(s), 3 insight(s)" in res["lines"][0])

    def test_unchanged_insights_repeat_weekly_once_ones_never_and_once_actions_wake_once(self):
        state = {}
        res = hq.monitor_run(state, NOW, {}, ["a", "b"])
        hq.monitor_store(state, res["update"], "monitor", NOW)
        self.assertEqual(len(res["insights"]), 2)
        res = hq.monitor_run(state, NOW + 86_400_000, {}, ["a", "b"])  # B's text changed (prev n=1): shown
        self.assertEqual(res["insights"], ["INSIGHT [b] B says 1"])
        hq.monitor_store(state, res["update"], "monitor", NOW + 86_400_000)
        res = hq.monitor_run(state, NOW + 8 * 86_400_000, {}, ["a"])  # a week on: the unchanged A again
        self.assertEqual(res["insights"], ["INSIGHT [a] disk A is fine"])
        self.a_level, st2 = "action", {}
        res = hq.monitor_run(st2, NOW, {}, ["a"])
        self.assertEqual(res["actions"], ["ACT [a] disk A is fine"])
        hq.monitor_store(st2, res["update"], "monitor", NOW)
        res = hq.monitor_run(st2, NOW + 3_600_000, {}, ["a"])
        self.assertEqual((res["actions"], res["insights"]), ([], []))  # woke once; once-insight unchanged: quiet


    def fire(self, at, graph_ok=True):
        hq._clock["now"] = at
        with hq.locked_state() as st:
            hq.merge_updates(st, {"pr_cache": {}, "baseline_ms": at, "schedules": hq.schedule_items(st, at)[1]})
        return hq.run_local_schedules(at, graph_ok=graph_ok)





# ---------------------------------------------------------------- self-learning


class WatcherLastPoll(TempState):
    """G: state.watch.last_poll_ms is set on every watcher poll (liveness), under the state lock."""

    def test_each_poll_records_last_poll_ms(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": NOW, "watch": {"last_poll_ms": None}}))
        hq._clock["now"] = NOW
        env = {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}
        with mock.patch.dict(os.environ, env), mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "log_action"):
            hq.watch_loop(0, 0, 2, notify_user=False, src=Fixture(FIXTURE), sleep=lambda s: None)
        self.assertEqual(hq.load_state()["watch"]["last_poll_ms"], NOW)
        hq._clock["now"] = None

    def test_a_failed_orca_poll_still_records_it(self):
        hq._clock["now"] = NOW + 5
        hq.orca_down("orca: connection refused")
        self.assertEqual(hq.load_state()["watch"]["last_poll_ms"], NOW + 5)
        hq._clock["now"] = None


def _snap(items):
    return {"snapshot_id": "1", "attention": items, "errors": [], "workspaces": [],
            "_updates": {"pr_cache": {}, "baseline_ms": NOW}}


class WatchdogCore(TempState):
    """The parked watcher re-execs on an hq.py change, a lost wake fires again once, and `hq.py watchdog` judges
    the watcher from state (dead, wedged, stale, past deadline, a lost rewake) without counting watch-off time."""

    def setUp(self):
        super().setUp()
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": NOW}))

    def tearDown(self):
        hq._clock["now"] = None
        super().tearDown()

    def test_watcher_reexecs_when_hq_py_changes_and_sleeps_in_slices(self):
        stamps, slept, execs = iter(["a", "a", "b", "b", "b"]), [], []
        with mock.patch.object(hq, "collect", return_value=_snap([])), \
                mock.patch.object(hq, "code_stamp", lambda *a: next(stamps, "b")), \
                mock.patch.object(hq, "log_action"):
            kind, _ = hq.watch_loop(60, 120, 2, notify_user=False, sleep=slept.append, reexec=lambda: execs.append(1),
                                    stamp="a")
        self.assertEqual((kind, execs), ("reexec", [1]))
        self.assertLessEqual(max(slept), hq.WATCH_SLICE_S)  # sliced: a change is seen within one slice
        self.assertIn(hq.WATCH_REEXEC_SETTLE_S, slept)

        class OnePoll(Exception):
            pass

        def one(s):
            slept.append(s)
            raise OnePoll
        slept.clear()
        with mock.patch.object(hq, "collect", return_value=_snap([])), mock.patch.object(hq, "log_action"), \
                self.assertRaises(OnePoll):
            hq.watch_loop(60, 120, 2, notify_user=False, sleep=one)  # plain `hq.py watch`: one piece
        self.assertEqual(slept, [120])

    def test_park_records_itself_hands_the_lock_over_and_marks_a_deliberate_stop(self):
        lock = open(self.tmp / "watch.lock", "a+")
        calls = []

        def fake_loop(*a, **kw):
            kw["reexec"]()
            return "reexec", None
        args = SimpleNamespace(max_minutes=5)
        with mock.patch.object(hq, "watch_loop", fake_loop), mock.patch.object(hq, "log_action"):
            hq.park(args, lock, {"session": "s1", "started_ms": NOW, "execs": 0},
                    execve=lambda exe, argv, env: calls.append((argv, env)))
        rec = hq.load_state()["watch"]["watcher"]
        self.assertEqual((rec["pid"], rec["session"], rec["stamp"]), (os.getpid(), "s1", hq.code_stamp()))
        argv, env = calls[0]
        self.assertEqual(argv[2:], ["hook-stop", "--max-minutes", "5"])
        handoff = json.loads(env[hq.REEXEC_ENV])
        self.assertEqual((handoff["execs"], handoff["lock_fd"], handoff["session"]), (1, lock.fileno(), "s1"))
        # the kit's watcher stops on purpose after quiet heartbeats: recorded as "stopped", not a lost rewake
        with hq.locked_state() as st:
            st["watch"]["idle_heartbeats"] = hq.HOOK_IDLE_HEARTBEATS - 1
        with mock.patch.object(hq, "watch_loop", return_value=("timeout", None)), \
                mock.patch.object(hq, "SCHEDULES", []), mock.patch.object(hq, "log_action"):
            hq.park(args, lock, {"session": "s1"}, execve=None)
        rec = hq.load_state()["watch"]["watcher"]
        self.assertEqual(rec["ended"], "stopped")
        st = {**hq.load_state(), "hq_context": {"ms": NOW - 3_600_000}}
        later = rec["ended_ms"] + 60 * 60_000
        a = hq.watchdog_assess(st, later, rec["stamp"], 0, alive=lambda pid: False,
                               activity={"active": False, "last_ms": NOW - 3_600_000})
        self.assertEqual(a["problems"], [])
        lock.close()

    def test_a_losing_hook_copy_does_not_truncate_the_winners_line(self):
        held = hq.take_watch_lock()
        held.write("4242 winner\n")
        held.flush()
        self.assertIsNone(hq.take_watch_lock())
        self.assertEqual((self.tmp / "watch.lock").read_text(), "4242 winner\n")
        held.close()

    def test_a_lost_wake_fires_again_once_after_20_min_without_an_ack(self):
        hq._clock["now"] = NOW
        last = NOW - 25 * 60_000
        state = {"watch": {"last_wake_ms": last}, "acked": {"old:k": 1},
                 "woken": {"old:k": last - 3_600_000, "task_unmet:a": last + 10, "stuck:b": last + 10}}
        with mock.patch.object(hq, "log_action"):
            self.assertEqual(hq.refire_lost_wake(copy.deepcopy(state), True), [])  # HQ mid-turn: wait
            early = copy.deepcopy(state)
            early["watch"]["last_wake_ms"] = NOW - 10 * 60_000
            self.assertEqual(hq.refire_lost_wake(early, False), [])  # inside the receipt window
            acked = copy.deepcopy(state)
            acked["last_ack_ms"] = last + 60_000  # the cycle ran and acked: received
            self.assertEqual(hq.refire_lost_wake(acked, False), [])
            st = copy.deepcopy(state)
            self.assertEqual(sorted(hq.refire_lost_wake(st, False)), ["stuck:b", "task_unmet:a"])
            self.assertEqual(set(st["woken"]), {"old:k"})
            self.assertEqual(hq.refire_lost_wake(st, False), [])  # once per wake
            st["watch"]["last_wake_ms"] = NOW - 22 * 60_000  # the refire's own wake, still no ack
            st["woken"]["task_unmet:a"] = NOW - 22 * 60_000
            self.assertEqual(hq.refire_lost_wake(st, False), [])  # once per key: no 20-min loop
        hq.STATE_FILE.write_text(json.dumps({**state, "baseline_ms": NOW}))
        it = {**_it("stuck", key="stuck:b"), "new": True}
        with mock.patch.object(hq, "collect", return_value=_snap([it])), mock.patch.object(hq, "log_action"), \
                mock.patch.object(hq, "hq_busy_now", return_value=False):
            kind, snap = hq.watch_loop(0.02, 1, 2, notify_user=False, sleep=lambda s: None)
        self.assertEqual((kind, [i["key"] for i in snap["attention"]]), ("fresh", ["stuck:b"]))

    def test_watchdog_assess_names_every_failure_and_stays_quiet_when_healthy(self):
        now, stamp = NOW, "s1"
        live = {"watch": {"on": True, "last_poll_ms": now - 60_000,
                          "watcher": {"pid": 77, "stamp": "s1", "deadline_ms": now + 3_600_000}},
                "hq_context": {"ms": now - 25 * 60_000}}
        ok = lambda pid: pid == 77  # noqa: E731
        self.assertEqual(hq.watchdog_assess(live, now, stamp, now - 3_600_000, alive=ok)["problems"], [])
        dead = hq.watchdog_assess(live, now, stamp, 0, alive=lambda pid: False)
        self.assertIn("no live watcher (pid 77 gone", dead["problems"][0])
        self.assertEqual((dead["kill"], dead["wake"]), (None, True))
        stale = copy.deepcopy(live)
        stale["watch"]["last_poll_ms"] = now - 11 * 60_000
        a = hq.watchdog_assess(stale, now, stamp, 0, alive=ok)
        self.assertEqual((a["kill"], a["problems"][0][:29]), (77, "watcher pid 77 has not polled"))
        stale["watch"]["watcher"]["busy"] = {"what": "local schedules", "since_ms": now - 12 * 60_000}
        self.assertEqual(hq.watchdog_assess(stale, now, stamp, 0, alive=ok)["problems"], [])  # a young long step
        stale["watch"]["watcher"]["busy"]["since_ms"] = now - 40 * 60_000
        self.assertIn("busy with local schedules", hq.watchdog_assess(stale, now, stamp, 0, alive=ok)["problems"][0])
        self.assertEqual(hq.watchdog_assess(live, now, "s2", now - 60_000, alive=ok)["problems"], [])  # re-exec due
        a = hq.watchdog_assess(live, now, "s2", now - 3 * 60_000, alive=ok)
        self.assertEqual((a["kill"], a["problems"][0][:30]), (77, "watcher pid 77 runs old code ("))
        late = copy.deepcopy(live)
        late["watch"]["watcher"]["deadline_ms"] = now - 10 * 60_000
        self.assertIn("past its deadline", hq.watchdog_assess(late, now, stamp, 0, alive=ok)["problems"][0])
        lost = copy.deepcopy(live)  # it woke HQ 25 min ago and no HQ turn ended since
        lost["watch"]["watcher"].update(ended_ms=now - 25 * 60_000, ended="fresh")
        lost["hq_context"]["ms"] = now - 30 * 60_000
        a = hq.watchdog_assess(lost, now, stamp, 0, alive=lambda pid: False)
        self.assertEqual((a["kill"], a["wake"], a["problems"][0][:33]), (None, True, "the watcher delivered a fresh at "))
        self.assertEqual(hq.watchdog_assess(lost, now, stamp, 0, alive=ok, hq_working=True)["problems"], [])
        got = copy.deepcopy(lost)
        got["hq_context"]["ms"] = now - 21 * 60_000  # a turn ended after the wake: received
        self.assertEqual(hq.watchdog_assess(got, now, stamp, 0, alive=ok)["problems"], [])
        off = copy.deepcopy(live)
        off["watch"]["on"] = False
        self.assertEqual(hq.watchdog_assess(off, now, stamp, 0, alive=ok)["off"], True)

    def test_watchdog_does_not_count_the_time_watch_mode_was_off(self):
        off_ms, on_ms = NOW - 9 * 3_600_000, NOW - 60_000
        st = {"watch": {"on": True, "on_since_ms": on_ms, "last_poll_ms": off_ms - 30_000,
                        "watcher": {"pid": 5, "stamp": "s1", "deadline_ms": off_ms + 3_600_000}},
              "hq_context": {"ms": off_ms}}
        act = {"active": False, "last_ms": off_ms}
        a = hq.watchdog_assess(st, NOW, "s1", 0, alive=lambda pid: True, activity=act)
        self.assertEqual((a["problems"], a["kill"]), ([], None))
        a = hq.watchdog_assess(st, NOW + 11 * 60_000, "s1", 0, alive=lambda pid: True, activity=act)
        self.assertTrue(any("has not polled for 12 min" in x for x in a["problems"]), a["problems"])
        hq._clock["now"] = NOW
        with hq.locked_state() as s2:
            s2["watch"] = {"on": False}
        with mock.patch("sys.stdout", io.StringIO()), mock.patch.object(hq, "log_action"):
            hq.cmd_watch_mode(SimpleNamespace(mode="on", min_priority=None, interval=None))
        self.assertEqual(hq.load_state()["watch"]["on_since_ms"], NOW)
        hq._clock["now"] = NOW + 5_000
        with mock.patch("sys.stdout", io.StringIO()), mock.patch.object(hq, "log_action"):
            hq.cmd_watch_mode(SimpleNamespace(mode="on", min_priority=2, interval=None))
        self.assertEqual(hq.load_state()["watch"]["on_since_ms"], NOW)  # only the off -> on switch stamps it

    def test_watchdog_tick_kills_a_wedged_watcher_and_types_one_wake(self):
        hq._clock["now"] = NOW
        hq.STATE_FILE.write_text(json.dumps({"watch": {"on": True, "last_poll_ms": NOW - 15 * 60_000,
                                                       "watcher": {"pid": 4242, "stamp": hq.code_stamp()}},
                                             "hq_context": {"ms": NOW - 3_600_000, "handle": "term_hq"}}))
        src = SimpleNamespace(terminals=lambda: [{"handle": "term_hq", "connected": True, "writable": True}],
                              worktrees=lambda: [])
        sends, kills = [], []
        send = lambda a: sends.append(a.text) or (0, {"ok": True})  # noqa: E731

        def tick():
            out = io.StringIO()
            with mock.patch.object(hq, "locate", lambda h: (None, None, None)), \
                    mock.patch.object(hq, "stray_watchers", lambda keep: []), mock.patch.object(hq, "log_action"), \
                    mock.patch("sys.stdout", out), self.assertRaises(SystemExit):
                hq.cmd_watchdog(SimpleNamespace(dry_run=False), src=src, alive=lambda pid: True,
                                kill=lambda pid, sig: kills.append(pid), send=send)
            return json.loads(out.getvalue())
        first = tick()
        self.assertEqual((first["killed"], first["wake"]["sent"]), ([4242], True))
        self.assertIn("has not polled for 15 min", sends[0])
        second = tick()  # the next tick 0 min later: killed again, but no second typed wake
        self.assertEqual((len(sends), second["wake"]["sent"]), (1, False))
        self.assertIn("min ago", second["wake"]["refused"])
        self.assertEqual(hq.load_state()["watch"]["watchdog"]["fails"], 2)

    def test_a_fresh_home_counts_idle_from_its_first_record_never_from_epoch(self):
        dead = lambda pid: False  # noqa: E731
        a = hq.watchdog_assess({"watch": {}}, NOW, "s1", 0, alive=dead)  # no turn, no poll, no tick yet
        self.assertEqual((a["problems"], a["idle_min"]), ([], 0))
        a = hq.watchdog_assess({"watch": {"watchdog": {"first_ms": NOW - 30 * 60_000}}}, NOW, "s1", 0, alive=dead)
        self.assertEqual(a["idle_min"], 30)
        self.assertIn("last poll never; HQ idle 30 min", a["problems"][0])
        a = hq.watchdog_assess({"first_seen_ms": NOW - 45 * 60_000,
                                "watch": {"watchdog": {"first_ms": NOW - 30 * 60_000}}}, NOW, "s1", 0, alive=dead)
        self.assertEqual(a["idle_min"], 45)  # the earliest record: the first snapshot
        # a real turn stamp still counts as before (a home upgraded without first_ms)
        a = hq.watchdog_assess({"watch": {}, "hq_context": {"ms": NOW - 90 * 60_000}}, NOW, "s1", 0, alive=dead)
        self.assertEqual(a["idle_min"], 90)
        # a watcher recorded a minute ago that has not polled yet is not "not polled for 29 million min"
        rec = {"watch": {"watcher": {"pid": 77, "stamp": "s1", "recorded_ms": NOW - 60_000,
                                     "deadline_ms": NOW + 3_600_000}}, "hq_context": {"ms": NOW - 60_000}}
        a = hq.watchdog_assess(rec, NOW, "s1", 0, alive=lambda pid: pid == 77)
        self.assertEqual((a["problems"], a["kill"]), ([], None))

        # the tick persists its first time, so the clock is stable from tick to tick
        hq.STATE_FILE.write_text(json.dumps({}))
        src = SimpleNamespace(terminals=lambda: [], worktrees=lambda: [])

        def tick():
            out = io.StringIO()
            with mock.patch.object(hq, "stray_watchers", lambda keep: []), mock.patch.object(hq, "log_action"), \
                    mock.patch("sys.stdout", out):
                try:
                    hq.cmd_watchdog(SimpleNamespace(dry_run=False), src=src, alive=dead,
                                    kill=lambda pid, sig: self.fail("nothing to kill"), send=lambda a: (1, {}))
                except SystemExit:
                    pass
            return json.loads(out.getvalue())
        hq._clock["now"] = NOW
        self.assertEqual((tick()["ok"], hq.load_state()["watch"]["watchdog"]["first_ms"]), (True, NOW))
        hq._clock["now"] = NOW + 30 * 60_000
        later = tick()
        self.assertEqual((later["ok"], later["hq_idle_min"]), (False, 30))
        self.assertEqual(hq.load_state()["watch"]["watchdog"]["first_ms"], NOW)

    def test_a_dry_run_tick_writes_nothing_healthy_or_not(self):
        src = SimpleNamespace(terminals=lambda: [{"handle": "term_hq", "connected": True, "writable": True}],
                              worktrees=lambda: [])
        healthy = {"watch": {"watchdog": {"first_ms": NOW - 60_000, "last_ms": NOW - 60_000}},
                   "hq_context": {"ms": NOW - 60_000, "handle": "term_hq"}}
        wedged = {"watch": {"on": True, "last_poll_ms": NOW - 15 * 60_000,
                            "watcher": {"pid": 4242, "stamp": hq.code_stamp()}},
                  "hq_context": {"ms": NOW - 3_600_000, "handle": "term_hq"}}

        def files():
            return {p.name: p.read_bytes() for p in sorted(self.tmp.rglob("*")) if p.is_file()}

        for label, state, ok in (("healthy", healthy, True), ("wedged", wedged, False)):
            hq.STATE_FILE.write_text(json.dumps(state, indent=1))
            before = files()
            hq._clock["now"] = NOW
            out = io.StringIO()
            with mock.patch.object(hq, "locate", lambda h: (None, None, None)), \
                    mock.patch.object(hq, "stray_watchers", lambda keep: []), mock.patch("sys.stdout", out):
                try:
                    hq.cmd_watchdog(SimpleNamespace(dry_run=True), src=src, alive=lambda pid: True,
                                    kill=lambda pid, sig: self.fail("a dry run kills nothing"),
                                    send=lambda a: self.fail("a dry run types nothing"))
                except SystemExit:
                    pass
            got = json.loads(out.getvalue())
            self.assertEqual((got["ok"], got["dry_run"]), (ok, True), label)
            self.assertEqual(files(), before, label)  # state.json byte for byte, no .bak, no actions.log line


class ResultDelivery(TempState):
    """A task result cannot be lost: its verdict wakes HQ past every watch filter, the Stop gate holds the turn until
    the reply names it and the task is closed, recall and the cycle list it, and the watchdog flags an unseen one."""

    SINCE = NOW - 3_600_000

    def setUp(self):
        super().setUp()
        hq._clock["now"] = NOW

    def tearDown(self):
        hq._clock["now"] = None
        super().tearDown()

    def task(self, tid="T7", status="running", kind="task_done", rms=None, **kw):
        rms = rms or NOW - 20 * 60_000
        t = {"id": tid, "title": "Fix the login redirect", "status": status, "result_ms": rms,
             "result": "HQ-RESULT: done — fixed", "worktree_id": "wt-a", "workspace": "web-fix",
             "verdict": {"key": f"{kind}:pane:{tid}@{rms}", "kind": kind, "seen_ms": rms}, **kw}
        return t

    def put(self, *tasks, **extra):
        st = {"baseline_ms": NOW, "result_gate_since_ms": self.SINCE, "tasks": {t["id"]: t for t in tasks}, **extra}
        hq.STATE_FILE.write_text(json.dumps(st))

    def gate(self, text, active=False, absent=False):
        payload = {"cwd": str(hq.HQ_HOME), "stop_hook_active": active}
        if not absent:
            payload["last_assistant_message"] = text
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(hq.HQ_HOME), "ORCA_TERMINAL_HANDLE": ""}), \
                mock.patch.object(hq, "log_action"), mock.patch.object(hq, "first_user_prompt", return_value=""):
            return hq.result_gate(payload)

    def test_result_need_follows_the_verdict_the_close_and_the_name(self):
        since = self.SINCE
        self.assertEqual(hq.result_need(self.task(), since), "name+close")
        self.assertEqual(hq.result_need(self.task(kind="task_unmet"), since), "name")
        self.assertIsNone(hq.result_need(self.task(kind="task_progress"), since))  # CI still runs: not yet
        self.assertEqual(hq.result_need(self.task(named_ms=NOW), since), "close")
        self.assertEqual(hq.result_need(self.task(status="done"), since), "name")  # a silent close (ack) is not delivery
        self.assertIsNone(hq.result_need(self.task(status="done", named_ms=NOW), since))
        self.assertIsNone(hq.result_need(self.task(rms=since - 1), since))  # older than the gate: not held
        self.assertIsNone(hq.result_need(self.task()))  # no gate start recorded yet: nothing held
        t = self.task()
        hq.result_latch_update(t, since)
        t.pop("verdict")  # a later turn ("Noted") dropped the verdict: the latch keeps the need
        self.assertEqual(hq.result_need(t, since), "name+close")

    def test_merge_updates_records_the_verdict_once_and_stamps_the_gate_start(self):
        fresh = {"pr_cache": {}, "baseline_ms": NOW}
        st0 = {"tasks": {"T6": {"id": "T6", "status": "running", "result_ms": NOW - 1000}}}
        hq.merge_updates(st0, {**fresh, "task_verdicts": {"T6": {"key": f"task_done:p:T6@{NOW - 1000}",
                                                                 "kind": "task_done"}}})
        self.assertEqual(st0["result_gate_since_ms"], NOW)  # first poll after the update stamps the gate start
        self.assertNotIn("result_latch", st0["tasks"]["T6"])  # a result from before it is not held
        st = {"result_gate_since_ms": NOW - 5000, "tasks": {"T7": {"id": "T7", "status": "running",
                                                                    "result_ms": NOW - 1000}}}
        v = {"key": f"task_done:p:T7@{NOW - 1000}", "kind": "task_done"}
        hq.merge_updates(st, {"pr_cache": {}, "baseline_ms": NOW, "task_verdicts": {"T7": v}})
        self.assertEqual((st["tasks"]["T7"]["verdict"]["seen_ms"], st["result_gate_since_ms"]), (NOW, NOW - 5000))
        self.assertEqual(st["tasks"]["T7"]["result_latch"], {"ms": NOW - 1000, "need": "name+close"})
        hq._clock["now"] = NOW + 60_000
        hq.merge_updates(st, {"pr_cache": {}, "baseline_ms": NOW, "task_verdicts": {"T7": v}})
        self.assertEqual(st["tasks"]["T7"]["verdict"]["seen_ms"], NOW)  # first seen stays
        hq.merge_updates(st, {"pr_cache": {}, "baseline_ms": NOW, "task_verdicts": {"T7": None}})
        self.assertNotIn("verdict", st["tasks"]["T7"])

    def test_the_gate_holds_the_turn_until_the_reply_names_it_and_it_is_closed(self):
        self.put(self.task())
        out = self.gate("Done for now.")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("T7 \"Fix the login redirect\" — name it in your final reply AND close it", ctx)
        self.assertIn("hq.py task close --id T7", ctx)
        self.assertTrue(hq.load_state()["result_gate_ran_ms"])
        out = self.gate("- **T7** · fixed the login redirect (PR merged)", active=True)
        self.assertIn("already named; close it", out["hookSpecificOutput"]["additionalContext"])
        with hq.locked_state() as st:
            st["tasks"]["T7"]["status"] = "done"
        self.assertIsNone(self.gate("closed", active=True))
        self.assertEqual(hq.result_pending_lines(hq.load_state()), [])

    def test_an_exact_title_names_it_and_an_empty_reply_is_silent(self):
        self.put(self.task(status="done"))
        self.assertIsNotNone(self.gate(""))  # a silent turn never falls back to earlier text
        self.assertIsNone(self.gate("Fix the login redirect: merged."))

    def test_the_gate_gives_up_after_three_blocks_and_never_runs_outside_hq(self):
        self.put(self.task())
        self.assertIsNotNone(self.gate("nothing"))
        for _ in range(hq.RESULT_GATE_MAX_BLOCKS - 1):
            self.assertIsNotNone(self.gate("nothing", active=True))
        self.assertIsNone(self.gate("nothing", active=True))  # never wedge HQ
        self.assertTrue(hq.load_state()["result_gate"]["gave_up_ms"])
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.tmp / "elsewhere")}):
            self.assertIsNone(hq.result_gate({"cwd": str(self.tmp / "elsewhere"), "last_assistant_message": "x"}))

    def test_without_the_flag_a_quick_repeat_still_counts_towards_the_give_up(self):
        self.put(self.task())
        for _ in range(hq.RESULT_GATE_MAX_BLOCKS):
            self.assertIsNotNone(self.gate("nothing"))
        self.assertIsNone(self.gate("nothing"))  # 4th block on the same set within 5 min, stop_hook_active unset
        hq._clock["now"] = NOW + (hq.RESULT_GATE_REPEAT_S + 60) * 1000
        self.assertIsNotNone(self.gate("nothing"))  # a later fresh turn starts a new count

    def test_the_real_task_done_path_makes_a_pending_result(self):
        data, state, _, _ = with_task("Found it.\nHQ-RESULT: done — two flaky tests")
        data["reports"] = {"T1": 120}
        state["result_gate_since_ms"] = 1
        snapshot(data, state=state, with_pr=True)
        t = state["tasks"]["T1"]
        self.assertEqual((t["verdict"]["kind"], hq._verdict_turn(t["verdict"])), ("task_done", t["result_ms"]))
        self.assertEqual([(x["id"], n) for x, n in hq.results_undelivered(state)], [("T1", "name+close")])
        t["status"] = "reported"  # what `ack` of its task_done does: still pending, it needs `task close`
        self.assertEqual([(x["id"], n) for x, n in hq.results_undelivered(state)], [("T1", "name+close")])
        t["named_ms"] = t["result_ms"]
        self.assertEqual([(x["id"], n) for x, n in hq.results_undelivered(state)], [("T1", "close")])
        t["status"] = "done"  # `task close`
        self.assertEqual(hq.results_undelivered(state), [])

    def test_quiet_hours_hold_the_undelivered_rewake(self):
        self.put(self.task(), watch={"on": True, "quiet": "00:00-23:59"})
        with mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "in_quiet_hours", return_value=True):
            snap = hq.collect(Fixture(FIXTURE), with_pr=False, with_git=False, with_inbox=False, state=hq.load_state())
        self.assertEqual([it for it in snap["attention"] if it["kind"] == "result_undelivered"], [])

    def test_the_hook_fails_open_and_prints_the_block(self):
        self.put(self.task())
        buf = io.StringIO()
        payload = json.dumps({"cwd": str(hq.HQ_HOME), "last_assistant_message": "ok"})
        with mock.patch.object(hq.sys, "stdin", io.StringIO(payload)), mock.patch("sys.stdout", buf), \
                mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(hq.HQ_HOME), "ORCA_TERMINAL_HANDLE": ""}), \
                mock.patch.object(hq, "log_action"), mock.patch.object(hq, "first_user_prompt", return_value=""):
            hq.cmd_hook_result_gate(SimpleNamespace())
        self.assertEqual(json.loads(buf.getvalue())["hookSpecificOutput"]["hookEventName"], "Stop")
        with mock.patch.object(hq, "result_gate", side_effect=SystemExit(2)), mock.patch("sys.stdout", io.StringIO()) as o, \
                mock.patch.object(hq.sys, "stdin", io.StringIO("{}")), mock.patch.object(hq, "log_action"):
            hq.cmd_hook_result_gate(SimpleNamespace())
        self.assertEqual(o.getvalue(), "")

    def test_recall_lists_pending_results_first_and_warns_when_the_gate_is_not_wired(self):
        self.put(self.task(), hq_context={"ms": NOW - 5 * 60_000}, result_gate_ran_ms=NOW - 3_600_000)
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf), mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": ""}):
            hq.cmd_recall(SimpleNamespace(**{k: None for k in ("max_bytes",)}))
        text = buf.getvalue()
        self.assertIn("## MUST REPORT FIRST — task results not delivered (1)", text)
        self.assertIn("RESULT GATE NOT WIRED", text)
        self.assertIn("RESULTS NOT DELIVERED (1): T7", hq.cycle({**_snap([]), "generated_at": "x", "first_run": False,
                                                                 "results_pending":
                                                                 hq.result_pending_lines(hq.load_state()),
                                                                 "counts": {"workspaces": 0, "attached": 0, "asleep": 0,
                                                                            "agents": {"working": 0, "monitoring": 0,
                                                                                       "waiting": 0, "done": 0}}}))

    def test_a_verdict_wakes_past_min_priority_and_quiet_kinds_but_not_quiet_hours(self):
        it = {**_it("task_done", key=f"task_done:pane:T7@{NOW}"), "new": True}
        self.put(self.task(), watch={"on": True, "min_priority": 1, "last_wake_ms": NOW - 60_000})
        with mock.patch.object(hq, "collect", return_value=_snap([it])), mock.patch.object(hq, "log_action"), \
                mock.patch.object(hq, "hq_busy_now", return_value=False):
            kind, snap = hq.watch_loop(0.02, 1, None, notify_user=False, sleep=lambda s: None)
        self.assertEqual((kind, snap["wake"]["reason"]), ("fresh", "result"))
        self.put(self.task(), watch={"on": True, "quiet": "00:00-23:59", "last_wake_ms": NOW - 60_000})

        class OnePoll(Exception):
            pass

        def stop(_):
            raise OnePoll
        with mock.patch.object(hq, "collect", return_value=_snap([it])), mock.patch.object(hq, "log_action"), \
                mock.patch.object(hq, "hq_busy_now", return_value=False), \
                mock.patch.object(hq, "in_quiet_hours", return_value=True), self.assertRaises(OnePoll):
            hq.watch_loop(60, 1, None, notify_user=False, sleep=stop)

    def test_the_watchdog_flags_an_unseen_result_with_a_healthy_watcher_and_types_one_wake(self):
        t = self.task()
        t["verdict"]["seen_ms"] = NOW - 15 * 60_000
        st = {"tasks": {"T7": t}, "hq_context": {"ms": NOW - 30 * 60_000, "handle": "term_hq"},
              "watch": {"on": True, "last_poll_ms": NOW - 60_000,
                        "watcher": {"pid": 9, "stamp": "s", "deadline_ms": NOW + 3_600_000}}}
        act = {"active": False, "last_ms": NOW - 30 * 60_000}
        a = hq.watchdog_assess(st, NOW, "s", 0, alive=lambda pid: True, activity=act)
        self.assertEqual((a["kill"], a["late_results"]), (None, [t["verdict"]["key"]]))
        self.assertIn("task result(s) no HQ turn has seen: T7 task_done", a["problems"][0])
        seen = copy.deepcopy(st)
        seen["woken"] = {t["verdict"]["key"]: NOW - 40 * 60_000}  # a wake named it and a turn ended after it
        self.assertEqual(hq.watchdog_assess(seen, NOW, "s", 0, alive=lambda pid: True, activity=act)["problems"], [])
        hq.STATE_FILE.write_text(json.dumps(st))
        src = SimpleNamespace(terminals=lambda: [{"handle": "term_hq", "connected": True, "writable": True}],
                              worktrees=lambda: [])
        sends = []

        def tick():
            out = io.StringIO()
            with mock.patch.object(hq, "locate", lambda h: (None, None, None)), \
                    mock.patch.object(hq, "code_stamp", lambda *a: "s"), \
                    mock.patch.object(hq, "stray_watchers", lambda keep: []), mock.patch.object(hq, "log_action"), \
                    mock.patch("sys.stdout", out), self.assertRaises(SystemExit):
                hq.cmd_watchdog(SimpleNamespace(dry_run=False), src=src, alive=lambda pid: True,
                                kill=lambda pid, sig: None, send=lambda a: sends.append(a.text) or (0, {"ok": True}))
            return json.loads(out.getvalue())
        self.assertTrue(tick()["wake"]["sent"])
        hq._clock["now"] = NOW + 5 * 60_000
        self.assertIn("typed already", tick()["wake"]["refused"])
        self.assertEqual(len(sends), 1)

    def test_collect_raises_result_undelivered_after_15_min(self):
        self.put(self.task())
        state = hq.load_state()
        with mock.patch.object(hq, "load_policy", return_value={}):
            snap = hq.collect(Fixture(FIXTURE), with_pr=False, with_git=False, with_inbox=False, state=state)
        items = [it for it in snap["attention"] if it["kind"] == "result_undelivered"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["priority"], 1)
        self.assertIn("T7 (Fix the login redirect): result not delivered for 20 min", items[0]["why"])


class RecArchiveDecisions(TempState):
    """Closed decisions leave state.json for decisions-archive.jsonl once nothing live names them; every reader of
    closed decisions reads the archive too."""

    DAY = 86_400_000

    def seed(self, now):
        old = now - 20 * self.DAY
        decs = {
            "1": {"id": 1, "summary": "merge #12?", "proposal": "merge", "status": "done", "opened_ms": old,
                  "closed_ms": old, "owner_quote": "go 1", "key": "ci_failed:w:#12@a"},
            "2": {"id": 2, "summary": "pinned", "proposal": "p", "status": "declined", "opened_ms": old, "closed_ms": old},
            "3": {"id": 3, "summary": "young", "proposal": "p", "status": "done", "opened_ms": now, "closed_ms": now},
            "4": {"id": 4, "summary": "still open", "proposal": "p", "status": "open", "opened_ms": old},
            "5": {"id": 5, "summary": "linked", "proposal": "p", "status": "obsolete", "opened_ms": old,
                  "closed_ms": old}}
        st = {"decisions": decs, "decision_seq": 5,
              "followups": {"1": {"id": 1, "status": "open", "text": "check what D2 changed", "due": "2026-12-20"}},
              "tasks": {"T7": {"id": "T7", "status": "running", "decision": 5}}}
        hq.STATE_FILE.write_text(json.dumps(st))

    def run_archive(self, *argv):
        a = {"op": "run", "coll": None, "dry_run": False, "id": None, "all": False, "json": True}
        for k in argv:
            a.update(k)
        return json.loads(io_capture(lambda: hq.cmd_archive(SimpleNamespace(**a))))

    def test_run_moves_only_old_closed_unpinned_ones_and_every_reader_still_finds_them(self):
        now = hq.now_ms()
        self.seed(now)
        dry = self.run_archive({"dry_run": True})
        self.assertEqual(dry["decisions"]["would_archive"], ["1"])  # 2: a follow-up names D2; 5: a task's decision
        self.assertIn("1", hq.load_state()["decisions"])
        out = self.run_archive()
        self.assertEqual(out["decisions"]["archived"], ["1"])
        st = hq.load_state()
        self.assertEqual(sorted(st["decisions"]), ["2", "3", "4", "5"])
        self.assertTrue(st["rec_archive"]["decisions"]["armed_ms"])
        line = json.loads(hq.archive_path("decisions").read_text().splitlines()[0])
        self.assertEqual((line["id"], line["status"]), (1, "done"))
        self.assertTrue(line["archived_ms"])
        self.assertEqual(hq.rec_get(st, "decisions", "D1")["owner_quote"], "go 1")  # no archived_ms on read
        self.assertNotIn("archived_ms", hq.rec_get(st, "decisions", 1))
        self.assertEqual(sorted(hq.recs_all(st, "decisions"), key=int), ["1", "2", "3", "4", "5"])
        self.assertNotIn("1", hq.recs_since(st, "decisions", now - self.DAY))  # a young window opens no file
        self.assertIn("1", hq.recs_since(st, "decisions", now - 30 * self.DAY))
        self.assertIsNone(hq.next_link_refusal(st, "decision:1"))
        self.assertIn("D1:", io_capture(lambda: hq.cmd_show(SimpleNamespace(refs=["D1"], fields=None))))
        rows = json.loads(io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="list", all=True, limit=50))))
        self.assertEqual([r["id"] for r in rows], [1, 2, 3, 4, 5])  # live and archived, in id order
        self.assertEqual(self.run_archive()["decisions"]["archived"], [])  # nothing more is due
        # the next id never reuses an archived one
        with mock.patch("sys.stdin", io.StringIO(json.dumps([{"summary": "a", "proposal": "b"}]))):
            out = json.loads(io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="open", id=None, json=True))))
        self.assertEqual(out[0]["id"], 6)

    def test_a_write_by_id_restores_it_and_restore_puts_them_back(self):
        now = hq.now_ms()
        self.seed(now)
        self.run_archive()
        out = io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="supersede", id=1, note="the release moved",
                                                                 by=None, json=True)))
        self.assertIn("superseded", out)
        d = hq.load_state()["decisions"]["1"]
        self.assertTrue(d["unarchived_ms"] and d["superseded"])
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as e:
            io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="keep", id=2, why="x", json=False)))
        self.assertIn("declined, not open", str(e.exception))
        res = self.run_archive({"op": "restore", "all": True})
        self.assertEqual(res["decisions"]["already_in_state"], ["1"])
        self.assertNotIn("armed_ms", hq.load_state()["rec_archive"]["decisions"])
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            self.run_archive({"op": "restore"})  # no --id, no --all
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            self.run_archive({"coll": "tasks"})  # not an archived collection

    def test_the_watchers_pass_runs_armed_collections_every_6_hours(self):
        now = hq.now_ms()
        self.seed(now)
        self.assertIsNone(hq.rec_archive_tick(now))  # never armed: nothing runs, no lock taken
        self.run_archive({"dry_run": True})
        self.assertIsNone(hq.rec_archive_tick(now))  # a dry run arms nothing
        with hq.locked_state() as st:
            st["rec_archive"] = {"decisions": {"armed_ms": 1}}
        self.assertEqual(hq.rec_archive_tick(now)["decisions"]["archived"], ["1"])
        self.assertIsNone(hq.rec_archive_tick(now + 3_600_000))  # not due yet
        with hq.locked_state() as st:
            st["decisions"]["2"]["closed_ms"] = now - 30 * self.DAY
            st["followups"]["1"]["status"] = "done"  # D2 is no longer pinned
        self.assertEqual(hq.rec_archive_tick(now + 7 * 3_600_000)["decisions"]["archived"], ["2"])

    def test_rotation_segments_and_torn_lines(self):
        now = hq.now_ms()
        self.seed(now)
        self.run_archive()
        p = hq.archive_path("decisions")
        with p.open("a") as f:
            f.write('{"id": 9, "status": "do')  # a torn last line
        seg = hq.archive_rotate("decisions", cap_bytes=1)
        self.assertRegex(seg, r"^decisions-archive-\d{8}-\d{8}\.jsonl$")
        self.assertFalse(p.exists())
        with hq.locked_state() as st:
            st["decisions"]["2"]["closed_ms"] = now - 30 * self.DAY
            st["followups"]["1"]["status"] = "done"
            hq.rec_archive_run(st, "decisions", now)
        self.assertEqual(json.loads(p.read_text())["id"], 2)  # a fresh live file after the rotation
        self.assertEqual(sorted(hq.archived("decisions")), ["1", "2"])  # the segment and the live file, torn line skipped
        self.assertEqual([x.name for x, _ in hq.archive_segments("decisions")], [seg])

    def test_hq_records_reads_the_same_records(self):
        import importlib.util
        now = hq.now_ms()
        self.seed(now)
        self.run_archive()
        hq.archive_rotate("decisions", cap_bytes=1)
        spec = importlib.util.spec_from_file_location("hq_records", HERE.parent / "scripts" / "hq_records.py")
        hr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hr)
        st = hq.load_state()
        self.assertEqual(hr.records("decisions", state_path=str(hq.STATE_FILE)), hq.recs_all(st, "decisions"))
        self.assertEqual(sorted(hr.load_state(str(hq.STATE_FILE))["decisions"], key=int), ["1", "2", "3", "4", "5"])
        self.assertEqual(hr.COLLS, tuple(hq.ARCHIVE_NAMES))

    def test_the_retro_and_hindsight_readers_see_archived_decisions(self):
        import importlib.util
        now = hq.now_ms()
        self.seed(now)
        self.run_archive()
        kit = HERE.parents[2]
        for name, path in (("lost", kit / "skills" / "openhq-retro" / "scripts" / "lost.py"),
                           ("rebuild", kit / "templates" / "hindsight" / "rebuild.py")):
            self.assertIn("hq_records.load_state(", path.read_text(), name)
        spec = importlib.util.spec_from_file_location("lost_t", kit / "skills" / "openhq-retro" / "scripts" / "lost.py")
        lost = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lost)
        cands = lost.candidates(lost.hq_records.load_state(str(hq.STATE_FILE)), 0)
        self.assertIn(1, [c[1] for c in cands if c[0] == "decision"])


class RawDecisionReaders(unittest.TestCase):
    """Closed decisions can live in decisions-archive.jsonl, so a raw state["decisions"] read sees only the open and
    the young closed ones. Every raw read left in hq_core.py is listed here with why it is safe; a new one fails until
    it reads through rec_get / recs_all / recs_since / rec_restore_for_write or is added with a reason."""

    OPEN_ONLY = {  # each reads open decisions only (never archived: the age counts from closed_ms)
        "annotate_decisions": 1, "answer_capture_note": 2, "answered_ack_blockers": 1, "answered_gate": 2,
        "answered_rows": 1, "asks_rows": 1, "cleanup_assess": 1, "graph_facts": 1, "hq_refs_block": 1,
        "sibling_assess": 1, "task_waits_on": 1, "terminal_closes": 1,
        "collect": 1,  # a finished task's decision still open; missing and archived both mean closed
    }
    WRITERS = {"cmd_decision": 1}  # new ids and open ones; by id it goes through rec_restore_for_write / rec_get

    def raw_reads(self):
        import ast
        import collections
        tree = ast.parse((HERE.parent / "scripts" / "hq_core.py").read_text())
        cnt, stack = collections.Counter(), []

        def dec(n):
            return isinstance(n, ast.Constant) and n.value == "decisions"

        class V(ast.NodeVisitor):
            def visit_FunctionDef(self, n):
                stack.append(n.name)
                self.generic_visit(n)
                stack.pop()
            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_Call(self, n):
                if isinstance(n.func, ast.Attribute) and n.func.attr in ("get", "setdefault", "pop") and n.args \
                        and dec(n.args[0]):
                    cnt[stack[-1] if stack else "<module>"] += 1
                self.generic_visit(n)

            def visit_Subscript(self, n):
                if dec(n.slice):
                    cnt[stack[-1] if stack else "<module>"] += 1
                self.generic_visit(n)
        V().visit(tree)
        return cnt

    def test_every_raw_decision_read_is_listed(self):
        allowed = {**self.OPEN_ONLY, **self.WRITERS}
        extra = {f: n for f, n in self.raw_reads().items() if n > allowed.get(f, 0)}
        self.assertEqual(extra, {}, "raw state['decisions'] reads miss archived decisions: use rec_get / recs_all / "
                                    "recs_since (writes: rec_restore_for_write), or list the function here with why")


class AsksChanged(OwnerAsksTest):
    """`asks --changed` prints "Waiting for you: unchanged (N)." while the rows are unchanged since a reply showed the
    block; the Stop hook logs a full unchanged block as a reprint (journal only); no "maybe resolved" label (a
    snapshot line for HQ instead, `decision keep` silences it); claim lint logs only."""

    def record(self, text, session="s1", active=False, transcript=None):
        hq.reply_record({"last_assistant_message": text, "session_id": session, "stop_hook_active": active,
                         "transcript_path": transcript})
        return [f for r in (json.loads(x) for x in hq.ACTIONS_LOG.read_text().splitlines()
                            if x.strip()) if r.get("action") == "reply_lint" for f in r["findings"]] \
            if hq.ACTIONS_LOG.exists() else []

    def test_changed_prints_the_one_line_only_after_a_reply_showed_the_block(self):
        self.open([{"summary": "CI red", "proposal": "fix"}])
        full = self.asks(changed=True)
        self.assertTrue(full.startswith("## Waiting for you (1)"))
        self.assertEqual(self.asks(changed=True), full)  # read-only: a second call does not flip
        self.assertEqual(self.record(full + "\n## Done\n- x"), [])
        self.assertEqual(self.asks(changed=True).strip(), "Waiting for you: unchanged (1).")
        self.open([{"summary": "new", "proposal": "p"}])  # the rows changed: the full block again
        self.assertTrue(self.asks(changed=True).startswith("## Waiting for you (2)"))
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": ""}):  # a new or compacted session: in full again
            io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=5, no_deja=True)))
        self.assertTrue(self.asks(changed=True).startswith("## Waiting for you (2)"))

    def test_a_full_unchanged_block_is_a_journal_reprint_in_the_same_session_only(self):
        self.open([{"summary": "CI red", "proposal": "fix"}])
        block = self.asks()
        self.assertEqual(self.record(block + "\nx"), [])
        [f] = self.record(block + "\ny")
        self.assertIn("reprint of an unchanged 'Waiting for you (1)' block", f)
        self.assertEqual(len(self.record(block + "\nz", session="s2")), 1)  # a new session's briefing: no new one
        self.assertEqual(len(self.record(block + "\nw", session="s2", active=True)), 1)  # a Stop continuation
        self.assertEqual(hq.load_state()["asks_shown"]["session"], "s2")

    def test_a_block_not_pasted_verbatim_is_never_stored_and_a_stale_one_line_is_a_finding(self):
        self.open([{"summary": "CI red", "proposal": "fix"}])
        self.record("## Waiting for you (3)\n**1** · decide · x")  # not the current block
        self.assertNotIn("asks_shown", hq.load_state())
        [f] = self.record("Waiting for you: unchanged (1).")  # never shown: the line stands for nothing
        self.assertIn("but the block changed", f)
        self.record(self.asks())
        self.assertEqual(len(self.record("Waiting for you: unchanged (1).")), 1)  # fine now: no new finding
        self.assertEqual(len(self.record("Waiting for you: unchanged (4).")), 2)  # a wrong count

    def test_stale_decision_goes_to_the_snapshot_line_and_keep_silences_it(self):
        self.open([{"key": "ci_failed:w:#1@a", "summary": "CI red", "proposal": "fix"}])
        with hq.locked_state() as st:
            hq.annotate_decisions(st, {"attention": [], "errors": []})
        self.assertNotIn("resolved", self.asks())
        self.assertIn("! MAYBE RESOLVED decisions (1): 1 — their item is gone", hq.stale_line(["1"]))
        io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="keep", id=1, why="still the user's")))
        self.assertNotIn("stale_ms", hq.load_state()["decisions"]["1"])
        snap = {"attention": [], "errors": []}
        with hq.locked_state() as st:
            hq.annotate_decisions(st, snap)
        self.assertTrue(snap["open_decisions"][0]["still_current"])
        self.assertNotIn("stale_ms", hq.load_state()["decisions"]["1"])
        with hq.locked_state() as st:  # its item came back: the kept marker clears
            hq.annotate_decisions(st, {"attention": [{"key": "ci_failed:w:#1@a"}], "errors": []})
        self.assertNotIn("stale_kept_ms", hq.load_state()["decisions"]["1"])

    def test_claim_lint_logs_only(self):
        rows = [{"type": "user", "message": {"content": "go"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "a", "name": "Bash",
                                                                "input": {"command": "hq.py task close --id T5"}}]}}]
        p = self.tmp / "c.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        self.assertEqual(hq.claim_lint(str(p), "- **T5** · saved the result"), [])
        [f] = hq.claim_lint(str(p), "- **T7** · sent to the reviewer")
        self.assertIn("T7", f)
        self.assertEqual(hq.claim_lint(str(p), "- **T7** · working since 10:00 · x\nCI is not working"), [])
        self.assertEqual(hq.claim_lint(str(p), 'they said "sent"'), [])
        self.assertTrue(hq.claim_lint(str(p), "- **T7** · sent to reviewer"))
        self.record("Nothing is waiting for you.\n- **T7** · sent", transcript=str(p))
        rows = [json.loads(x) for x in hq.ACTIONS_LOG.read_text().splitlines()]
        self.assertEqual([r["action"] for r in rows if "lint" in r["action"]], ["claim_lint"])


class AnsweredDecisions(TempState):
    """The user's answer to an open decision: hook-prompt marks it, asks shows it as in progress, the Stop hook holds
    the turn once, ack refuses, `decision keep` undoes a false mark."""

    def cap(self, prompt, open_ids):
        return {h["id"]: h["outcome"] for h in hq.answer_capture(prompt, open_ids)}

    def test_answer_forms(self):
        o = {7, 12, 13, 14, 120, 121, 130}
        self.assertEqual(self.cap("12 go", o), {12: "done"})
        self.assertEqual(self.cap("go 12", o), {12: "done"})
        self.assertEqual(self.cap("skip 13", o), {13: "declined"})
        self.assertEqual(self.cap("go 12, skip 13", o), {12: "done", 13: "declined"})
        self.assertEqual(self.cap("go 12 and 13", o), {12: "done", 13: "done"})
        self.assertEqual(self.cap("go 12, no rush", o), {12: "done"})  # the lead word wins
        self.assertEqual(self.cap("skip 13, ok?", o), {13: "declined"})
        self.assertEqual(self.cap("go 12?", o), {})  # a question back
        self.assertEqual(self.cap("12 done", o), {12: "done"})
        self.assertEqual(self.cap("12 go 13 no", o), {12: "done", 13: "declined"})
        self.assertEqual(self.cap("12 and 13 ok", o), {12: "done", 13: "done"})
        self.assertEqual(self.cap("12-14 ok", o), {12: "done", 13: "done", 14: "done"})  # a range of open ones
        self.assertEqual(self.cap("7 - 1", o), {7: "done"})  # option 1, not a range down to 1
        self.assertEqual(self.cap("12 - yes, but after the release", o), {12: "done"})
        self.assertEqual(self.cap("12 - let's wait for the vendor first", o), {12: None})  # words: close or keep
        self.assertEqual(self.cap("12 - I told you already", o), {12: None})  # an answer; the words say no outcome
        self.assertEqual(self.cap("120 merge it after lunch", o), {120: None})  # a big id at the start: an answer
        self.assertEqual(self.cap("13 - fix the flaky test first, then merge?", o), {13: None})  # an order wins
        self.assertEqual(self.cap("yes, 12 go", o), {12: "done"})
        self.assertEqual(self.cap("12 no", o), {12: "declined"})
        q = hq.answer_capture("12 - yes, after the release", o)[0]["quote"]
        self.assertEqual(q, "12 - yes, after the release")
        self.assertEqual(hq.answer_capture("go 12, skip 13", o)[1]["quote"], "skip 13")

    def test_what_is_not_an_answer(self):
        o = {2, 5, 10, 12, 120, 300, 700}
        for p in ("wait 5 minutes", "2 PRs are red", "in 10 days", "12?", "explain 12", "what do you mean in 12?",
                  "300 ms is fine", "700-800 usd", "it costs 120 €", "5%", "the 2 tests failed again", "12",
                  "#12 is merged", "v2.12 is out", "<task-notification>12 go</task-notification>",
                  "[from OpenHQ] Task T7: 12 go", "OpenHQ watch: 2 new item(s). Run the HQ cycle for them.",
                  '<cross-session-message from="x" from-name="y">12 go</cross-session-message>', "12 go"):
            open_ids = o if p != "12 go" else {13}  # a number of a decision that is not open never counts
            self.assertEqual(hq.answer_capture(p, open_ids), [], p)

    def test_multi_line_answer_splits_only_at_a_line_start(self):
        o = {120, 121, 122}
        got = {h["id"]: h["quote"] for h in hq.answer_capture(
            "120 - approved, merge it today.\n121 - same, but bundle it with 120 and drop the old flag", o)}
        self.assertEqual(got, {120: "120 - approved, merge it today.",
                               121: "121 - same, but bundle it with 120 and drop the old flag"})
        got = self.cap("120 - yes\n121 - no\n122 go", o)
        self.assertEqual(got, {120: "done", 121: "declined", 122: "done"})

    def test_an_image_alone_answers_the_only_open_decision(self):
        self.assertEqual(hq.answer_capture("[Image #1]", {12}), [{"id": 12, "quote": "[screenshot]", "outcome": None}])
        self.assertEqual(hq.answer_capture("[Image #1]", {12, 13}), [])  # which one: unknown
        self.assertEqual(hq.answer_capture("[Image #1] look", {12}), [])

    def test_commands_quote_the_words_and_name_the_outcome(self):
        self.assertEqual(hq.decision_answer_commands(12, "12 go", "done"), [
            "hq.py decision close --id 12 --outcome done --owner-quote '12 go'",
            'hq.py decision keep --id 12 --why "<why this was not an answer>"'])
        both = hq.decision_answer_commands(12, "12 - it's fine", None, keep=False)
        self.assertEqual(len(both), 3)  # done, declined, keep: the words do not say
        self.assertIn("--outcome declined", both[1])
        self.assertIn("--owner-quote '12 - it'\"'\"'s fine'", both[0])

    # ---- the flow through the hooks
    def seed(self, n=2):
        st = {"decisions": {str(i): {"id": i, "summary": f"ask {i}", "proposal": "p", "status": "open",
                                     "opened_ms": 1} for i in range(1, n + 1)}}
        hq.STATE_FILE.write_text(json.dumps(st))

    def hook(self, prompt):
        payload = json.dumps({"prompt": prompt, "cwd": str(self.tmp)})
        with mock.patch.object(hq, "HQ_HOME", self.tmp), mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": "",
                                                                                     "ORCA_TERMINAL_HANDLE": ""}), \
                mock.patch("sys.stdin", io.StringIO(payload)), mock.patch("sys.stdout", io.StringIO()) as buf:
            hq.cmd_hook_prompt(SimpleNamespace())
        return buf.getvalue()

    def stop(self):
        payload = json.dumps({"cwd": str(self.tmp), "last_assistant_message": "ok"})
        with mock.patch.object(hq, "HQ_HOME", self.tmp), mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": "",
                                                                                     "ORCA_TERMINAL_HANDLE": ""}), \
                mock.patch("sys.stdin", io.StringIO(payload)), mock.patch("sys.stdout", io.StringIO()) as buf, \
                mock.patch.object(hq, "first_user_prompt", return_value=""):
            hq.cmd_hook_result_gate(SimpleNamespace())
        return buf.getvalue()

    def ack(self, force=False):
        st = hq.load_state()
        st.update(last_snapshot_id="1", snapshots={"1": []})
        hq.STATE_FILE.write_text(json.dumps(st))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(hq, "auto_cleanup_catchup"):
            try:
                hq.cmd_ack(SimpleNamespace(snapshot=None, force_unlinked=force))
                return 0, out.getvalue()
            except SystemExit as e:
                return e.code, out.getvalue()

    def keep(self, n, why="the 1 was a count, not an answer", js=False):
        return io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="keep", id=n, why=why, json=js)))

    def test_hook_marks_asks_shows_in_progress_stop_holds_once_then_ack_refuses(self):
        self.seed(2)
        out = json.loads(self.hook("1 - yes, go ahead"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("the user answered decision(s) 1 (marked answered", out)
        self.assertIn("`hq.py decision close --id 1 --outcome done --owner-quote '1 - yes, go ahead'`", out)
        d = hq.load_state()["decisions"]["1"]
        self.assertEqual((d["answered_quote"], d["answered_outcome"]), ("1 - yes, go ahead", "done"))
        text = io_capture(lambda: hq.cmd_asks(SimpleNamespace(format="text", tasks=False)))
        self.assertEqual(text.rstrip("\n").splitlines(), [
            "## Waiting for you (1)", "### Blocks work (1)", "**2** · decide · ask 2 → p", "",
            "**1** · in progress on your answer · ask 1 («1 - yes, go ahead»)"])
        self.assertEqual([r["id"] for r in json.loads(io_capture(lambda: hq.cmd_asks(
            SimpleNamespace(format="json", tasks=False))))], [2])
        gate = json.loads(self.stop())["hookSpecificOutput"]
        self.assertEqual(gate["hookEventName"], "Stop")
        self.assertIn("the user answered **1** («1 - yes, go ahead»)", gate["additionalContext"])
        self.assertEqual(self.stop(), "")  # once per answer
        code, out = self.ack()
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["commands"][0],
                         "hq.py decision close --id 1 --outcome done --owner-quote '1 - yes, go ahead'")
        rows = [json.loads(x) for x in hq.ACTIONS_LOG.read_text().splitlines()]
        self.assertTrue(any(r.get("action") == "ack_refused" and r.get("keys") == ["decision:1"] for r in rows))
        code, _ = self.ack(force=True)  # the override is journalled
        self.assertEqual(code, 0)
        self.assertTrue(any(e["text"].startswith("ack --force-unlinked past 1 answered")
                            for e in hq.read_timeline(1, include_superseded=True)))
        # a new answer re-arms the Stop hold; closing ends it all
        self.hook("1 go")
        self.assertNotEqual(self.stop(), "")
        io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="close", id=1, outcome="done", note=None,
                                                           owner_quote="1 go", json=False)))
        self.assertEqual((self.stop(), self.ack()[0]), ("", 0))

    def test_ack_refuses_after_the_grace_when_no_stop_came(self):
        self.seed(1)
        st = hq.load_state()
        st["decisions"]["1"].update(answered_ms=hq.now_ms() - (hq.ANSWERED_ACK_AFTER_MIN + 1) * 60_000,
                                    answered_quote="1 go", answered_outcome="done")
        hq.STATE_FILE.write_text(json.dumps(st))
        self.assertEqual(self.ack()[0], 2)
        st["decisions"]["1"]["answered_ms"] = hq.now_ms()
        hq.STATE_FILE.write_text(json.dumps(st))
        self.assertEqual(self.ack()[0], 0)  # fresh, and its Stop has not come yet

    def test_keep_makes_it_a_question_again_and_is_journalled(self):
        self.seed(1)
        self.hook("1 - fine")
        self.assertEqual(self.keep(1).strip(), "decision 1 kept open")
        d = hq.load_state()["decisions"]["1"]
        self.assertFalse(any(k.startswith("answered_") for k in d))
        self.assertEqual(d["answer_kept"][0]["quote"], "1 - fine")
        self.assertIn("**1** · decide · ask 1", io_capture(lambda: hq.cmd_asks(SimpleNamespace(format="text",
                                                                                                tasks=False))))
        self.assertTrue(any(e["text"].startswith("decision 1 kept open: «1 - fine» was not an answer")
                            for e in hq.read_timeline(1, include_superseded=True)))
        self.assertEqual(self.keep(1).strip(), "decision 1 kept open (no answer was marked)")
        self.assertEqual(json.loads(self.keep(1, js=True))["was_answered"], False)
        for _ in range(6):
            self.keep(1)
        self.assertEqual(len(hq.load_state()["decisions"]["1"]["answer_kept"]), 5)
        with mock.patch("sys.stderr", io.StringIO()):
            for kw in ({"why": "  "}, {"n": 9}):
                with self.assertRaises(SystemExit):
                    self.keep(**{"n": 1, **kw})
        self.assertIn("needs --id and --why", hq.cli_errors(hq.build_parser().parse_args(["decision", "keep", "--id", "1"])))

    def test_recall_lists_the_answered_ones(self):
        self.seed(2)
        self.hook("2 ok")
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": ""}):
            text = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=5, no_deja=True)))
        self.assertIn("## Answered by the user, not closed yet (1; `decision close` or `decision keep`)", text)
        self.assertIn("- 2 · in progress on your answer · ask 2 («2 ok»)", text)

    def test_a_task_session_and_a_busy_lock_mark_nothing(self):
        self.seed(1)
        with mock.patch.object(hq, "task_session", return_value=True):
            self.assertEqual(self.hook("1 go"), "")
        self.assertNotIn("answered_ms", hq.load_state()["decisions"]["1"])
        import fcntl
        with open(self.tmp / "state.lock", "w") as lock, mock.patch.object(hq, "ANSWER_LOCK_S", 0.1):
            fcntl.flock(lock, fcntl.LOCK_EX)
            out = json.loads(self.hook("1 go"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("NOT marked (state lock busy)", out)
        self.assertNotIn("answered_ms", hq.load_state()["decisions"]["1"])


class CorrectionCapture(TempState):
    """A: owner corrections -> `correction` journal entries -> linked rules -> `rule_verdict_due` (P3)."""

    def hook(self, prompt, cwd=None):
        payload = json.dumps({"prompt": prompt, "cwd": str(cwd or self.tmp)})
        buf = io.StringIO()
        with mock.patch.object(hq, "HQ_HOME", self.tmp), mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": ""}), \
                mock.patch("sys.stdin", io.StringIO(payload)), mock.patch("sys.stdout", buf):
            hq.cmd_hook_prompt(SimpleNamespace())
        return buf.getvalue()

    def corrections(self):
        return [e for e in hq.read_timeline(30, include_superseded=True) if e.get("kind") == "correction"]

    def test_correction_cues_and_ordinary_prompts(self):
        for p in ("no, I told you", "No, the other PR", "wrong repo",
                  "I told you to wait", "you pinged him again", "don't post there", "[Image #2] no, wrong one"):
            self.assertIsNotNone(hq.correction_cue(p), p)
        for p in ("run the review", "run it again please", "nothing new?", "news?", "internet down",
                  "<task-notification>no</task-notification>", "Base directory for this skill: … no, wrong",
                  "[from OpenHQ] Task T1 … don't", "OpenHQ watch: 2 new item(s). no", "x" * 400 + " wrong"):
            self.assertIsNone(hq.correction_cue(p), p)

    def test_hook_records_once_prints_one_line_and_never_blocks(self):
        out = self.hook("no, I told you: leave alone Slack")
        ctx = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "UserPromptSubmit")
        cid = self.corrections()[0]["id"]
        self.assertIn(f"correction noted ({cid})", ctx["additionalContext"])
        self.assertLess(len(out), 300)
        self.assertEqual(self.hook("no, I told you: leave alone Slack"), "")  # same text within 10 min: once
        self.assertEqual(self.hook("start review"), "")
        self.assertEqual(len(self.corrections()), 1)
        self.assertEqual(self.corrections()[0]["source"], "prompt-hook")

    def test_hook_outside_the_hq_home_and_on_bad_input_does_nothing(self):
        self.assertEqual(self.hook("no, wrong", cwd="/tmp"), "")
        with mock.patch.object(hq, "HQ_HOME", self.tmp), mock.patch("sys.stdin", io.StringIO("{not json")), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            hq.cmd_hook_prompt(SimpleNamespace())  # no exception, no output
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(self.corrections(), [])

    def note(self, **kw):
        base = dict(text=None, repo=None, at=None, supersedes=None, rule=False, verdict=None, about=None,
                    event=None, source=None, correction=None)
        with mock.patch("sys.stdout", io.StringIO()) as out:
            hq.cmd_note(SimpleNamespace(**{**base, **kw}))
        return json.loads(out.getvalue())

    def test_a_rule_links_the_fresh_correction_and_comes_due_after_7_days_without_verdict(self):
        self.hook("you forgot the reviewer again")
        cid = self.corrections()[0]["id"]
        rid = self.note(text="Re-request the reviewer after addressing comments", rule=True)
        self.assertEqual(rid.get("about"), cid)  # auto-linked
        plain = self.note(text="unrelated rule", rule=True)
        self.assertNotIn("about", plain)  # the correction is already answered
        rows = hq.read_timeline(30, include_superseded=True)
        self.assertEqual(hq.rule_verdicts_due(rows, hq.now_ms()), [])  # too young
        later = hq.now_ms() + 15 * 86_400_000
        self.assertEqual([e["id"] for e in hq.rule_verdicts_due(rows, later)], [rid["id"]])
        self.note(verdict="helped", about=rid["id"])
        self.assertEqual(hq.rule_verdicts_due(hq.read_timeline(30, include_superseded=True), later), [])

    def test_rule_verdict_due_is_a_p3_item_that_never_wakes(self):
        old = NOW / 1000 - 20 * 86400
        data = {**FIXTURE, "timeline": [
            {"id": "nc1", "kind": "correction", "text": "no, wrong", "epoch": old - 60, "ts": "2026-09-21T10:00"},
            {"id": "nr1", "kind": "note", "rule": True, "about": "nc1", "text": "Rule X", "epoch": old, "ts": "2026-09-21T10:05"},
            {"id": "nr2", "kind": "note", "rule": True, "text": "Rule Y (no correction)", "epoch": old, "ts": "2026-09-21"}]}
        got = items(snapshot(data), "rule_verdict_due")
        self.assertEqual([(i["priority"], i["worktree_id"]) for i in got], [(3, "rules:verdicts")])
        self.assertEqual(got[0]["evidence"], ["nr1 2026-09-21: Rule X"])
        reason, _ = hq.wake_reason([it for it in got if it["priority"] <= 2], {})
        self.assertIsNone(reason)
        hq._clock["now"] = None


class RefusalShapes(TempState):
    """D: send/start refusals counted by shape; 3 in 7 days feed suggest_rules; one built-in render retry."""

    def test_shapes_normalise_the_texts(self):
        self.assertEqual(hq.refusal_shape("terminal printed 1.2s ago; it is still rendering")[0], "pane still rendering")
        self.assertEqual(hq.refusal_shape("ESCALATE: policy for web-app is 'approve': …")[0],
                         "repo autonomy needs the owner")
        a, b = hq.refusal_shape("weird 'x1' thing 42"), hq.refusal_shape("weird 'y2' thing 7")
        self.assertEqual(a, b)

    def test_three_of_one_shape_in_a_week_become_a_rule_suggestion(self):
        hq._clock["now"] = NOW
        for _ in range(2):
            hq.record_refusal("send", "terminal printed 0.4s ago; it is still rendering", "mobile-app")
        self.assertEqual(hq.refusal_suggestions(hq.load_state()), [])
        hq.record_refusal("start", "terminal printed 2s ago; it is still rendering", "mobile-app")
        hq.record_refusal("send", "the agent is mid-turn; wait for it", "mobile-app")
        rows = hq.refusal_suggestions(hq.load_state())
        self.assertEqual([(r["repo"], r["count"]) for r in rows], [("mobile-app", 3)])
        self.assertIn("send/start refused 3x in 7 days: pane still rendering", rows[0]["line"])
        self.assertIn(rows[0]["line"], [r["line"] for r in hq.suggest_rules(hq.load_state(), None, {})])
        hq._clock["now"] = NOW + 8 * 86_400_000  # a week later they have aged out
        self.assertEqual(hq.refusal_suggestions(hq.load_state()), [])
        hq._clock["now"] = None

    def send(self, refusals, **kw):
        args = SimpleNamespace(terminal="term_x", text="go on", enter=True, interrupt=False, force=False, user_asked=False,
                               reason="t", confirm_s=0, **kw)
        live = mock.MagicMock()
        live.return_value.screen.return_value = {"tail": [], "draft": None}
        sleeps = []
        with mock.patch.object(hq, "locate", return_value=({"handle": "term_x"}, {"repo": "mobile-app"}, None)), \
                mock.patch.object(hq, "LiveSource", live), mock.patch.object(hq, "policy_for", return_value={}), \
                mock.patch.object(hq, "preflight", side_effect=refusals) as pf, \
                mock.patch.object(hq, "fresh_session_refusal", return_value=None), \
                mock.patch.object(hq, "DRY_RUN", True), mock.patch.object(hq.time, "sleep", sleeps.append):
            code, payload = hq.do_send(args)
        return code, payload, pf.call_count, sleeps

    def test_still_rendering_is_retried_once_after_10_s(self):
        code, payload, calls, sleeps = self.send(["terminal printed 0.5s ago; it is still rendering", None])
        self.assertEqual((code, payload.get("retried"), calls, sleeps), (0, True, 2, [10]))
        code, payload, calls, sleeps = self.send(["terminal printed 0.5s ago; it is still rendering"] * 2)
        self.assertEqual((code, payload["retried"], calls, sleeps), (2, True, 2, [10]))
        self.assertEqual(payload["shape"], "pane still rendering")
        self.assertEqual(len(hq.load_state()["refusals"]["pane still rendering"]), 1)  # counted once, after the retry

    def test_mid_turn_and_no_render_retry_are_not_retried(self):
        code, payload, calls, sleeps = self.send(["the agent is mid-turn; wait for it"])
        self.assertEqual((code, calls, sleeps, "retried" in payload), (2, 1, [], False))
        code, _, calls, sleeps = self.send(["terminal printed 0.5s ago; it is still rendering"], no_render_retry=True)
        self.assertEqual((code, calls, sleeps), (2, 1, []))

    def test_retried_flag_is_kept_on_a_real_delivery(self):
        with mock.patch.object(hq, "_deliver", return_value=(0, {"ok": True, "delivered": "yes"})):
            args = SimpleNamespace(terminal="term_x", text="go", enter=True, interrupt=False, force=False,
                                   user_asked=False, reason="t", confirm_s=0)
            live = mock.MagicMock()
            live.return_value.screen.return_value = {"tail": [], "draft": None}
            with mock.patch.object(hq, "locate", return_value=({"handle": "term_x"}, {"repo": "r"}, None)), \
                    mock.patch.object(hq, "LiveSource", live), mock.patch.object(hq, "policy_for", return_value={}), \
                    mock.patch.object(hq, "preflight", side_effect=["it is still rendering", None]), \
                    mock.patch.object(hq, "fresh_session_refusal", return_value=None), \
                    mock.patch.object(hq.time, "sleep"):
                code, payload = hq.do_send(args)
        self.assertEqual((code, payload["retried"]), (0, True))


class ProposeShared(TempState):
    """E: a lead's propose_shared -> rule_suggestion row + one bullet in the next retro inputs file."""

    def setUp(self):
        super().setUp()
        self.retro = self.tmp / "HQ"
        self.patches.append(mock.patch.object(hq, "RETRO_DIR", self.retro))
        self.patches[-1].start()

    def test_next_friday(self):
        self.assertEqual(hq.next_retro_file(local_ms(2026, 10, 27, 12, 0)).name, "2026-10-30-retro-inputs.md")
        self.assertEqual(hq.next_retro_file(local_ms(2026, 10, 30, 18, 0)).name, "2026-10-30-retro-inputs.md")
        self.assertEqual(hq.next_retro_file(local_ms(2026, 10, 31, 9, 0)).name, "2026-11-06-retro-inputs.md")

    def test_retro_append_keeps_other_sections_and_is_idempotent(self):
        f = self.retro / "2026-10-30-retro-inputs.md"
        f.parent.mkdir(parents=True)
        f.write_text("# Retro 30.10: input\n\n## A\n- a1\n\n## From HQ self-learning\n- old\n\n## B\n- b1\n")
        self.assertTrue(hq.retro_append(f, "- new one"))
        self.assertFalse(hq.retro_append(f, "- new one"))
        self.assertEqual(f.read_text(), "# Retro 30.10: input\n\n## A\n- a1\n\n## From HQ self-learning\n"
                                        "- old\n- new one\n\n## B\n- b1\n")
        g = self.retro / "2026-11-06-retro-inputs.md"
        hq.retro_append(g, "- x")
        self.assertEqual(g.read_text(), "# Retro 06.11: input\n\n## From HQ self-learning\n- x\n")

    def test_collect_routes_it_once_into_state_rules_and_the_file(self):
        hq._clock["now"] = local_ms(2026, 10, 27, 12, 0)
        card = ("updated: 2026-10-27 11:00\nstate: active\nneeds_owner: none\nshipped: none\nrunning: 0\n"
                "next: x\npropose_shared: check gh pr list before shipping\n")
        state = {}
        data = {**FIXTURE, "now_ms": hq.now_ms(), "projects": {"mobile-app": {"text": card, "mtime_ms": hq.now_ms()}}}
        snapshot(data, state=state)
        self.assertEqual(state["rules_suggest"]["ts"], 0)  # suggestions recomputed on the next poll
        snapshot(data, state=state)  # the next poll: nothing new
        self.assertEqual(len(state["propose_shared"]), 1)
        rows = hq.shared_suggestions(state)
        self.assertEqual(rows[0]["line"], "[mobile-app] the lead proposes a shared rule: check gh pr list before shipping")
        self.assertIn(rows[0]["line"], [r["line"] for r in hq.suggest_rules(state, None, {})])
        hq.STATE_FILE.write_text(json.dumps(state))
        self.assertEqual(len(hq.file_propose_shared()), 1)
        self.assertEqual(hq.file_propose_shared(), [])  # filed once
        text = (self.retro / "2026-10-30-retro-inputs.md").read_text()
        self.assertIn("## From HQ self-learning\n- 27.10 propose_shared from the mobile-app lead: check gh pr list", text)
        hq._clock["now"] = None


class DriftScan(TempState):
    """B: banned / retired patterns over a fixture tree; allow-context and a ban-describing memory pass."""

    def test_hits_allowed_context_and_file_level_bans(self):
        d = self.tmp / "drift"
        d.mkdir()
        (d / "routing.md").write_text(
            "| row | Edits are never delegated. Turn it on with `ALLOW_GIT_PUSH=1` for the push |\n"
            "- never run `gh pr merge` yourself\n"
            "- merge it: gh pr merge 12 --squash\n"
            "- no `ALLOW_GIT_PUSH=1` in briefs\n")
        (d / "notes.md").write_text("cleanupPeriodDays: 0 keeps disk small\nSet ALLOW_GIT_PUSH=1 before pushing\n")
        (d / "policy.toml").write_text('brief = """then git push the branch"""\nbrief2 = """gt submit, never plain git push"""\n')
        (d / "self-learning.md").write_text("gh pr merge ALLOW_GIT_PUSH=1\n")
        files = {"hq": [d / "routing.md", d / "self-learning.md"], "global": [d / "notes.md"],
                 "briefs": [d / "policy.toml"]}
        found, upd = hq.check_banned_patterns({**mon_ctx(), "drift_files": files})
        got = sorted(f["text"].split(" — ")[0].split(" [")[0].replace(str(d), "D") for f in found)
        self.assertEqual(got, ["D/notes.md:1", "D/notes.md:2", "D/policy.toml:1", "D/routing.md:1", "D/routing.md:3"])
        self.assertEqual(upd["hits"], 5)
        self.assertGreaterEqual(upd["allowed"], 3)
        self.assertTrue(all(f["level"] == "insight" and f.get("repeat_d") == 6 for f in found))

    def test_weekly_drift_schedule_is_local_insight_only_and_catches_up(self):
        sc = next(s for s in hq.SCHEDULES if s["name"] == "weekly-drift")
        self.assertEqual((sc["cron"], sc["local"], sc["max_late_h"]), ("40 9 * * 1", "weekly_drift", 96))
        self.assertIn("weekly-drift", hq.MONITOR_SCHEDULES)
        fake = {"banned_patterns": lambda ctx: ([hq.finding("banned_patterns", "insight", "k", "f:1 x")], {}),
                "memory_verify": lambda ctx: ([], {})}
        with mock.patch.dict(hq.MONITOR_FUNCS, fake), mock.patch.object(hq, "load_policy", return_value={}):
            res = hq.LOCAL_SCHEDULES["weekly_drift"]({}, NOW)
        self.assertEqual((res["actions"], res["insights"]), ([], ["INSIGHT [banned_patterns] f:1 x"]))


class MemoryVerify(TempState):
    """F: HQ memory files: stale or missing `verified:`, and named paths / commands / labels that are gone."""

    def test_stale_verified_and_missing_facts(self):
        mem = self.tmp / "mem"
        mem.mkdir()
        real = self.tmp / "real.txt"
        real.write_text("x")
        (mem / "MEMORY.md").write_text("- index\n")
        (mem / "fresh.md").write_text(f"---\nname: a\nmetadata:\n  verified: 2026-10-20\n---\nSee `{real}` and "
                                      "`gh pr view 1`. The ~/gone/dir folder was removed on 20.10.\n")
        (mem / "old.md").write_text("---\nname: b\nverified: 2026-09-01\n---\n"
                                    "Run `nosuchtool-xyz --now` daily via dev.fake.job; log in ~/no/such/file.log.\n"
                                    "Agent dev.real.job is fine; `hq.py recall` and `note --text` are ours.\n")
        (mem / "none.md").write_text("---\nname: c\n---\nplain text\n")
        run = FakeRun([(["launchctl", "list"], (0, "PID\tStatus\tLabel\n12\t0\tdev.real.job\n", ""))])
        with mock.patch.object(hq, "run", run), mock.patch.object(hq, "LAUNCH_AGENTS_DIR", self.tmp / "LA"), \
                mock.patch.object(hq, "SHELL_RC", ()):
            found, upd = hq.check_memory_verify({**mon_ctx(now=local_ms(2026, 10, 27, 9, 45)), "memory_dir": mem})
        texts = sorted(f["text"].replace(hq.tilde(mem), "M") for f in found)
        self.assertEqual(texts, [
            "M/old.md:5 names command nosuchtool-xyz: not on PATH and not a zsh alias/function (may be a word, check)",
            "M/old.md:5 names label dev.fake.job: LaunchAgent label not loaded and no plist",
            "M/old.md:5 names path ~/no/such/file.log: path does not exist",
            "re-verify none.md: no `verified:` in its frontmatter — check it against its system of record, then set "
            "`verified: YYYY-MM-DD`",
            "re-verify old.md: verified 2026-09-01 (56 d ago) — check it against its system of record, then set "
            "`verified: YYYY-MM-DD`"])
        self.assertEqual(upd, {"files": 3, "stale": 2, "missing": 3})


# ---- cheap sweeps on sonnet, the zero-LLM Sentry check and the daily health digest

class SweepModel(TempState):
    """Headless sweeps run on a cheap model; a subagent they spawn inherits it, never the global Opus."""

    def test_every_headless_schedule_names_sonnet_and_its_fallback_prompt_too(self):
        headless = [s for s in hq.SCHEDULES if s.get("headless")]
        self.assertEqual(sorted(s["name"] for s in headless), ["github-sweep"])
        for s in headless:
            self.assertEqual(s["model"], "sonnet", s["name"])
            self.assertIn("model: sonnet", s["prompt"], s["name"])

    def test_run_claude_passes_model_and_subagent_model(self):
        done = mock.Mock(returncode=0, stdout="NO ACTION", stderr="")
        with mock.patch.object(hq, "SWEEP_CWD", self.tmp / "sweep"), \
                mock.patch.object(hq.subprocess, "run", return_value=done) as r:
            self.assertEqual(hq.run_claude("p", "Bash,Read", "sonnet"), (0, "NO ACTION", ""))
            cmd, kw = r.call_args[0][0], r.call_args[1]
            self.assertEqual(cmd[-2:], ["--model", "sonnet"])
            self.assertEqual(kw["env"]["CLAUDE_CODE_SUBAGENT_MODEL"], "sonnet")
            hq.run_claude("p", "Bash")
            self.assertNotIn("--model", r.call_args[0][0])


    def test_schedule_run_hands_the_schedule_model_to_the_runner(self):
        seen = {}

        def runner(prompt, tools, model=None):
            seen["model"] = model
            return 0, "SEEN 0\nNOTHING FOR THE OWNER", ""
        with mock.patch.object(hq, "DRY_RUN", False), mock.patch.object(hq, "SWEEP_CWD", self.tmp / "sweep"), \
                mock.patch("builtins.print"):
            hq.cmd_schedule_run(SimpleNamespace(name="github-sweep", slot="test-manual"), runner=runner)
        self.assertEqual(seen["model"], "sonnet")


def sentry_fixture(**over):
    day = hq.dt.date.fromtimestamp(NOW / 1000)
    org = {"org": "mobileco", "errors": [], "projects": {"1": "worker", "2": "mobileco-site", "3": "mystery"},
           "regressed": [{"project": "worker", "id": "WORKER-9", "title": "KeyError: engine", "culprit": "worker.run",
                          "count": 4, "users": 0, "level": "error", "link": "https://s/9"}],
           "new": [{"project": "mobileco-site", "id": "GL-2", "title": "Provider not found", "culprit": "",
                    "count": 2, "users": 0, "level": "error", "link": "https://s/2"},
                   {"project": "mystery", "id": "MY-1", "title": "boom", "culprit": "x", "count": 50, "users": 3,
                    "level": "error", "link": "https://s/1"}],
           "stats_1d": {"1": {"accepted": 90, "rate_limited": 5}, "2": {"accepted": 3}},
           "stats_8d": {"1": {"accepted": 160}, "2": {"accepted": 20}},
           "logs_1d": {"mobileco-site": 40}, "logs_8d": {"mobileco-site": 47},
           "quota": {"usage": 900, "reserved": 1000, "exceeded": False,
                     "period_end": str(day + hq.dt.timedelta(days=10)), "trial_end": str(day + hq.dt.timedelta(days=5))}}
    return [{**org, **over}, {"org": "blogco", "missing": "no read token (~/.config/blogco/sentry.env: SENTRY_AUTH_TOKEN)"}]


def hrow(project, light="green", signals=(), involve="no", autonomy="full"):
    return {"project": project, "light": light, "signals": list(signals), "involve": involve, "autonomy": autonomy}


def site_resp(code=200, body=b"", headers=None, ttfb=0.2, total=None):
    return {"url": "", "code": code, "ttfb": ttfb, "total": total if total is not None else ttfb, "headers": headers or {},
            "body": body, "error": None}


def sitemap(*urls):
    return ("<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>").encode()


def urllib_parse_qs(s):
    import urllib.parse
    return urllib.parse.parse_qs(s)


def bing_day(ms):
    return f"/Date({ms})/"


class RuleRetro(TempState):
    """an open rule (no verdict, older than RULE_VERDICT_DUE_D) is filed once into the retro inputs."""

    def setUp(self):
        super().setUp()
        self.retro = self.tmp / "HQ"
        for p in (mock.patch.object(hq, "RETRO_DIR", self.retro), mock.patch.object(hq, "load_policy", return_value={})):
            self.patches.append(p)
            p.start()
        self.now = local_ms(2026, 11, 2, 12, 0)
        day = 86400
        t = self.now / 1000
        self.rows = [
            {"id": "nold1", "kind": "note", "rule": True, "text": "Assign QA after review", "epoch": t - 20 * day},
            {"id": "nold2", "kind": "note", "text": "Rule: legacy  style\nrule", "epoch": t - 18 * day},
            {"id": "njudg", "kind": "note", "rule": True, "text": "judged rule", "epoch": t - 30 * day},
            {"id": "nverd", "kind": "verdict", "about": "njudg", "verdict": "helped", "epoch": t - 2 * day},
            {"id": "nnew", "kind": "note", "rule": True, "text": "fresh rule", "epoch": t - 3 * day},
            {"id": "nplain", "kind": "note", "text": "plain decision", "epoch": t - 40 * day},
        ]

    def test_files_open_rules_once_oldest_first(self):
        self.assertEqual([e["id"] for e in hq.rules_without_verdict(self.rows, self.now)], ["nold1", "nold2"])
        self.assertEqual(hq.file_rule_verdicts(self.now, self.rows, force=True), ["nold1", "nold2"])
        text = (self.retro / "2026-11-06-retro-inputs.md").read_text()
        self.assertIn("## From HQ self-learning", text)
        self.assertIn("- verdict due: rule nold1 (13.10) Assign QA after review → "
                      "`hq.py note --verdict helped|hurt|none|confounded --about nold1`", text)
        self.assertIn("rule nold2 (15.10) Rule: legacy style rule →", text)  # whitespace folded
        self.assertNotIn("judged rule", text)
        self.assertNotIn("fresh rule", text)
        self.assertEqual(hq.file_rule_verdicts(self.now, self.rows, force=True), [])  # once per rule
        self.assertEqual(json.loads(hq.STATE_FILE.read_text())["rule_retro"]["filed"]["nold1"],
                         str(self.retro / "2026-11-06-retro-inputs.md"))

    def test_gated_capped_per_file_and_switchable(self):
        with mock.patch.object(hq, "RULE_RETRO_MAX", 1):
            self.assertEqual(hq.file_rule_verdicts(self.now, self.rows, force=True), ["nold1"])
            self.assertEqual(hq.file_rule_verdicts(self.now, self.rows, force=True), [])  # the file is full
            nxt = self.now + 7 * 86_400_000
            self.assertEqual(hq.file_rule_verdicts(nxt, self.rows, force=True), ["nold2"])  # next week's file
        self.assertTrue((self.retro / "2026-11-13-retro-inputs.md").exists())
        self.assertEqual(hq.file_rule_verdicts(self.now + 60_000, self.rows), [])  # gated: ran a minute ago
        st = json.loads(hq.STATE_FILE.read_text())
        st.pop("rule_retro")
        st.setdefault("monitor", {}).setdefault("off", {})["rule_retro"] = 0
        hq.STATE_FILE.write_text(json.dumps(st))
        self.assertEqual(hq.file_rule_verdicts(self.now, self.rows, force=True), [])  # `monitor --off rule_retro`
        self.assertIn("rule_retro", hq.MONITOR_SWITCHES)


class SupersededDrift(TempState):
    """phrases of a superseded note that still sit in an instruction are drift."""

    def rows(self):
        t = NOW / 1000
        return [
            {"id": "n1", "kind": "note", "rule": True, "epoch": t - 9 * 86400,
             "text": "Rule: run `hq.py old-sweep --all` before a deploy; «ping in Slack every day»; keep `hq.py recall`"},
            {"id": "n2", "kind": "note", "rule": True, "epoch": t - 86400, "supersedes": "n1",
             "text": "Rule: the github-sweep schedule replaces it; keep `hq.py recall`"},
            {"id": "n3", "kind": "note", "epoch": t - 5 * 86400, "text": "decided: no phrases here"},
            {"id": "n4", "kind": "note", "epoch": t - 86400, "supersedes": "n3", "text": "decided otherwise"},
        ]

    def test_superseded_phrases_are_searched_with_allow_context(self):
        pats, bare = hq.superseded_patterns(self.rows())
        self.assertEqual(sorted(p[1].pattern for p in pats), sorted([re.escape("hq.py old-sweep --all"),
                                                                     re.escape("ping in Slack every day")]))
        self.assertEqual(bare, 1)  # n3 has no backtick / «» phrase
        d = self.tmp / "drift"
        d.mkdir()
        (d / "routing.md").write_text("- each morning run hq.py old-sweep --all\n"
                                      "- hq.py old-sweep --all is no longer used\n"
                                      "- keep hq.py recall at session start\n")
        (d / "notes.md").write_text("Must ping in Slack every day.\n")
        files = {"hq": [d / "routing.md"], "global": [d / "notes.md"], "briefs": []}
        found, upd = hq.check_banned_patterns({**mon_ctx(), "drift_files": files, "timeline_rows": self.rows()})
        got = sorted(f["text"].split(" — ")[0].replace(str(d), "D") for f in found)
        self.assertEqual([g.split(" [")[0] for g in got], ["D/notes.md:1", "D/routing.md:1"])
        self.assertTrue(all("[superseded:n1]" in f["text"] and "superseded by n2" in f["text"] for f in found))
        self.assertEqual((upd["hits"], upd["superseded_phrases"], upd["unsearchable"]), (2, 2, 1))

    def test_no_supersedes_no_extra_patterns(self):
        self.assertEqual(hq.superseded_patterns([r for r in self.rows() if not r.get("supersedes")]), ([], 0))


MON = local_ms(2026, 11, 2, 9, 0)  # Monday 2.11, 09:00 local


def _ob_item(kind, key, evidence=None, prio=None, seen=None, **extra):
    return {"kind": kind, "key": key, "priority": prio or hq.PRIORITY[kind], "repo": "web-app", "new": True,
            "workspace": extra.pop("workspace", "ws"), "why": f"{kind} why", "evidence": evidence or {},
            "seen_ms": seen, **extra}


def _ob_row(key="gh:acme/app#4567:c1", kind="pr_comment", **kw):
    r = {"key": key, "kind": kind, "priority": 2, "repo": "web-app", "items": [f"{kind}:x:1"], "refs": ["#4567"],
         "title": "t", "ref": "https://x/c1", "created_ms": MON, "open_since": MON, "reported_ms": None,
         "closed_ms": None, "close_reason": None, "linked": [],
         "src": {"slug": "acme/app", "number": 4567, "comment": "c1", "at": "2026-11-02T08:10:00Z", "thread": "TH1"}}
    r.update(kw)
    return r


class Obligations(TempState):
    """HQ pulse: event items open ledger rows; ack only reports; rows close on evidence or a link."""

    def tearDown(self):
        hq._clock["now"] = None
        super().tearDown()

    def write(self, st):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps(st))

    # 1. ledger rows
    def test_pr_comment_evidence_carries_ids_time_and_thread_and_rows_are_per_comment(self):
        base = hq.pr_comment_poll(PrCommentTest().inbox(), {}, 1000, "2026-11-02")
        inbox = PrCommentTest().inbox(threads=[PrCommentTest.c("a", "jo"), PrCommentTest.c("b", "tim")])
        inbox["authored"]["nodes"][0]["reviewThreads"]["nodes"][0]["id"] = "TH9"
        it = hq.pr_comment_poll(inbox, base, 2000, "2026-11-02")["pending"][0]
        self.assertEqual(it["evidence"]["slug"], "o/r")
        self.assertEqual([(c["id"], c["thread"], c["at"]) for c in it["evidence"]["comments"]],
                         [("a", "TH9", "2026-10-21T10:00:00Z"), ("b", "TH9", "2026-10-21T10:00:00Z")])
        rows = hq.obligation_specs(_ob_item("pr_comment", "pr_comment:pr:o/r#7:o/r#7:b", it["evidence"]))
        self.assertEqual([r["key"] for r in rows], ["gh:o/r#7:a", "gh:o/r#7:b"])
        self.assertEqual(rows[0]["src"]["thread"], "TH9")
        old = hq.obligation_specs(_ob_item("pr_comment", "pr_comment:k", {"pr": 7, "comments": [{"url": "u"}]}))
        self.assertEqual([(r["key"], r["ref"]) for r in old], [("item:pr_comment:k", "u")])  # old-format pending item


    def test_first_sync_seeds_current_items_only_and_acked_ones_come_in_reported(self):
        def sr(n):
            return _ob_item("schedule_result", f"schedule_result:github-sweep:{n}", {}, seen=MON - 3_600_000,
                            workspace="github-sweep", acts=[f"ACT web alert {n}: bump lib{n}"])
        items_ = [sr(1), sr(2), _ob_item("needs_input", "needs_input:x:", {})]
        k1, k2 = (hq.act_key("github-sweep", f"ACT web alert {n}: bump lib{n}") for n in (1, 2))
        upd = hq.obligations_sync(None, items_, {"schedule_result:github-sweep:1": MON - 60_000}, MON)
        self.assertTrue(upd["seed"])
        rows = upd["rows"]
        self.assertEqual(sorted(rows), sorted([k1, k2]))
        self.assertEqual((rows[k1]["reported_ms"], rows[k2]["reported_ms"]), (MON - 60_000, None))
        self.assertEqual({r["open_since"] for r in rows.values()}, {MON})  # seeded rows age from now: no flood
        self.assertEqual({r["created_ms"] for r in rows.values()}, {MON - 3_600_000})
        later = hq.obligations_sync(rows, items_, {}, MON + 1000)  # the same items again: nothing new
        self.assertFalse(later["seed"])
        self.assertEqual(later["rows"], {})
        self.assertEqual(hq.obligations_sync({}, items_, {"schedule_result:github-sweep:1": 0}, MON)["rows"][k1]["reported_ms"],
                         MON)  # an ack stored as 0 (old state format) still counts as reported

    def test_apply_merges_per_row_and_a_new_item_reopens_a_closed_row(self):
        k = "gh:acme/app#7:c1"
        ob = {k: _ob_row(k, items=["pr_comment:a"], reported_ms=MON,
                         closed_ms=MON + 5, close_reason="note n1", linked=[{"type": "note", "id": "n1"}])}
        ev = {"slug": "acme/app", "pr": 7, "comments": [{"id": "c1", "url": "u", "author": "peer-dev", "snippet": "?"}]}
        upd = hq.obligations_sync(ob, [_ob_item("pr_comment", "pr_comment:b", ev)], {}, MON + 10)
        ob[k]["linked"].append({"type": "decision", "id": 7})  # written by `decision open` meanwhile
        hq.obligations_apply(ob, upd, MON + 20)
        r = ob[k]
        self.assertEqual(r["items"], ["pr_comment:a", "pr_comment:b"])
        self.assertEqual((r["closed_ms"], r["reported_ms"], r["open_since"]), (None, None, MON + 20))
        self.assertEqual([l["type"] for l in r["linked"]], ["note", "decision"])  # links survive the merge
        closed = hq.obligations_apply(ob, {"close": {k: "x", "gone": "y"}}, MON + 30)
        self.assertEqual((closed, ob[k]["close_reason"]), ([k], "x"))
        hq.obligations_apply(ob, {"close": {k: "later"}}, MON + 40)
        self.assertEqual(ob[k]["close_reason"], "x")  # the first closure stands
        hq.obligations_apply(ob, {}, MON + 15 * 86_400_000)
        self.assertEqual(ob, {})  # closed rows are dropped after OBLIGATION_KEEP_D

    # 3. closure checks
    def test_github_closure_merged_thread_resolved_or_owner_reply_after_it(self):
        src = _ob_row()["src"]
        node = _pr(4567, reviewDecision="APPROVED",
                   comments={"nodes": []}, reviews={"nodes": []},
                   reviewThreads={"nodes": [{"id": "TH1", "isResolved": False, "comments": {"nodes": [
                       {"id": "c1", "createdAt": "2026-11-02T08:10:00Z", "author": {"login": "rev-bot"}}]}},
                       {"id": "TH2", "isResolved": False, "comments": {"nodes": [
                           {"id": "c9", "createdAt": "2026-11-02T09:00:00Z", "author": {"login": "me"}}]}}]})
        inbox = {"viewer": {"login": "me"}, "authored": {"nodes": [node]}, "merged": {"nodes": []}}
        self.assertIsNone(hq.gh_closure(src, inbox))  # the owner answered another thread only
        self.assertEqual(hq.gh_closure({**src, "thread": None}, inbox), "owner replied 2026-11-02T09:00")
        node["reviewThreads"]["nodes"][0]["comments"]["nodes"].append(
            {"id": "c2", "createdAt": "2026-11-02T08:00:00Z", "author": {"login": "me"}})
        self.assertIsNone(hq.gh_closure(src, inbox))  # a reply before the comment is no answer
        node["reviewThreads"]["nodes"][0]["comments"]["nodes"][-1]["createdAt"] = "2026-11-02T10:00:00Z"
        self.assertEqual(hq.gh_closure(src, inbox), "owner replied 2026-11-02T10:00")
        node["reviewThreads"]["nodes"][0]["comments"]["nodes"].pop()
        node["openThreads"] = {"nodes": [{"id": "TH1", "isResolved": True}]}
        self.assertEqual(hq.gh_closure(src, inbox), "review thread resolved")
        inbox["merged"]["nodes"] = [{"number": 4567, "repository": {"nameWithOwner": "acme/app"}}]
        self.assertEqual(hq.gh_closure(src, inbox), "PR #4567 merged")
        self.assertIsNone(hq.gh_closure(src, {"viewer": {"login": "me"}, "authored": {"nodes": []}}))  # absent: no evidence


    def test_link_status_and_closure(self):
        st = {"decisions": {"1": {"status": "open"}, "2": {"status": "done"}, "3": {"status": "obsolete"},
                            "4": {"status": "declined"}},
              "tasks": {"T5": {"status": "running"}, "T6": {"status": "abandoned"}, "T7": {"status": "done"}},
              "followups": {"8": {"status": "open"}}, "holds": {"9": {"status": "lifted", "refs": ["#1"]}}}
        ls = lambda t, i: hq.link_status(st, {"type": t, "id": i})  # noqa: E731
        self.assertEqual([ls("decision", 1), ls("decision", 2), ls("decision", 3), ls("decision", 4), ls("decision", 99)],
                         ["open", "done", "dead", "done", "dead"])
        self.assertEqual([ls("task", "T5"), ls("task", "T6"), ls("task", 7), ls("followup", 8), ls("hold", 9),
                          ls("note", "n1")], ["open", "dead", "done", "open", "dead", "done"])
        r = _ob_row(linked=[{"type": "decision", "id": 3}])
        self.assertFalse(hq.obligation_handled(st, r))  # an obsolete decision handled nothing
        r["linked"].append({"type": "task", "id": "T5"})
        self.assertTrue(hq.obligation_handled(st, r))
        self.assertIsNone(hq.link_closure(st, r))
        r["linked"].append({"type": "followup", "id": 8})
        st["followups"]["8"]["status"] = "done"
        self.assertEqual(hq.link_closure(st, r), "follow-up F8 closed")
        self.assertTrue(hq.obligation_handled({"holds": {"1": {"status": "open", "refs": ["#4567"]}}}, _ob_row()))

    # 4. pulse
    def test_working_ms_counts_weekday_working_hours_only(self):
        fri16, mon11 = local_ms(2026, 10, 30, 16, 0), local_ms(2026, 11, 2, 11, 0)
        self.assertEqual(hq.working_ms(fri16, mon11), 5 * 3_600_000)  # Fri 16-19 + Mon 9-11
        self.assertEqual(hq.working_ms(local_ms(2026, 10, 31, 10, 0), local_ms(2026, 11, 1, 18, 0)), 0)  # weekend
        self.assertEqual(hq.working_ms(local_ms(2026, 11, 2, 20, 0), local_ms(2026, 11, 3, 8, 0)), 0)  # night
        self.assertEqual(hq.working_ms(mon11, fri16), 0)

    def test_pulse_due_respects_age_links_holds_snooze_and_quiet_hours(self):
        hq._clock["now"] = MON + 7 * 3_600_000  # Mon 16:00: 7 working hours after 09:00
        st = {"obligations": {"a": _ob_row("a"), "b": _ob_row("b", open_since=MON + 2 * 3_600_000),
                              "c": _ob_row("c", linked=[{"type": "decision", "id": 1}]),
                              "d": _ob_row("d", refs=["#40001"]), "e": _ob_row("e", snooze_until="2026-11-03"),
                              "f": _ob_row("f", closed_ms=MON)},
              "decisions": {"1": {"status": "open"}},
              "holds": {"1": {"status": "open", "refs": ["#40001"]}}}
        self.assertEqual([r["key"] for r in hq.pulse_due(st, hq.now_ms())], ["a"])
        st["obligations"]["e"]["snooze_until"] = "2026-11-02"
        st["decisions"]["1"]["status"] = "obsolete"  # the decision died: the row is unhandled again
        self.assertEqual([r["key"] for r in hq.pulse_due(st, hq.now_ms())], ["a", "c", "e"])
        st["watch"] = {"quiet": "15:00-08:00"}
        self.assertEqual(hq.pulse_due(st, hq.now_ms()), [])
        self.assertEqual([hq.unhandled_priority(r) for r in (_ob_row(), _ob_row(kind="schedule_result"))], [1, 2])

    def _inbox(self, threads, comments=(), merged=()):
        node = _pr(4567, reviewDecision="APPROVED", comments={"nodes": list(comments)}, reviews={"nodes": []},
                   reviewThreads={"nodes": threads}, openThreads={"nodes": [
                       {"id": t["id"], "isResolved": t["isResolved"], "comments": {"nodes": t["comments"]["nodes"][:1]}}
                       for t in threads]})
        return {"viewer": {"login": "me"}, "qa_members": ["qa1"], "authored": {"nodes": [node]},
                "requested": {"nodes": []}, "merged": {"nodes": list(merged)}}

    def test_a_blind_ack_comes_back_as_unhandled_and_the_reply_closes_it(self):
        th = lambda *cs, resolved=False: {"id": "TH1", "isResolved": resolved, "comments": {"nodes": list(cs)}}  # noqa: E731
        c0 = {"id": "c0", "createdAt": "2026-11-02T07:00:00Z", "url": "https://x/c0", "bodyText": "nit",
              "author": {"login": "rev-bot"}}
        c1 = {"id": "c1", "createdAt": "2026-11-02T08:05:00Z", "url": "https://x/c1", "bodyText": "fix before merge",
              "author": {"login": "rev-bot"}}
        remotes = {w["path"]: "https://github.com/acme/app" for w in FIXTURE["worktrees"] if w.get("path")}
        state = {}

        def snap(at, inbox):
            data = {**FIXTURE, "now_ms": at, "inbox": inbox, "remotes": remotes}
            return snapshot(data, state=state)

        snap(MON, self._inbox([th(c0)]))  # first poll: baseline of the comments, the ledger is seeded empty
        self.assertEqual(state["obligations"], {})
        s2 = snap(MON + 600_000, self._inbox([th(c0, c1)]))
        pc = items(s2, "pr_comment")
        self.assertEqual(len(pc), 1)
        row = state["obligations"]["gh:acme/app#4567:c1"]
        self.assertEqual((row["items"], row["reported_ms"], row["src"]["thread"]), ([pc[0]["key"]], None, "TH1"))
        # a blind ack: refused while the row has no link
        self.write({**state, "snapshots": {"s2": [i["key"] for i in s2["attention"]]}, "last_snapshot_id": "s2"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
            hq.cmd_ack(SimpleNamespace(snapshot=None))
        self.assertEqual(e.exception.code, 2)
        self.assertEqual(json.loads(out.getvalue())["keys"], ["gh:acme/app#4567:c1"])
        self.assertNotIn("s2", hq.load_state().get("acked") or {})  # nothing was acked
        io_capture(lambda: hq.cmd_ack(SimpleNamespace(snapshot=None, force_unlinked=True)))
        state.clear()
        state.update(hq.load_state())
        self.assertTrue(state["obligations"]["gh:acme/app#4567:c1"]["reported_ms"])
        self.assertIsNone(state["obligations"]["gh:acme/app#4567:c1"]["closed_ms"])
        # 5 working hours later: still young; 7 h later: an `unhandled` P1, with the comment's URL
        self.assertEqual(items(snap(MON + 5 * 3_600_000, self._inbox([th(c0, c1)])), "unhandled"), [])
        s4 = snap(MON + 7 * 3_600_000, self._inbox([th(c0, c1)]))
        un = items(s4, "unhandled")
        self.assertEqual([(i["key"], i["priority"], i["evidence"]["url"]) for i in un],
                         [("unhandled:gh:acme/app#4567:c1:2026-11-02", 1, "https://x/c1")])
        self.assertEqual(state["obligations"]["gh:acme/app#4567:c1"]["pulsed_day"], "2026-11-02")
        # next day the pr_comment item has expired (24 h); the row has not: a new unhandled key for the day
        s5 = snap(MON + 25 * 3_600_000, self._inbox([th(c0, c1)]))
        self.assertEqual(items(s5, "pr_comment"), [])
        self.assertEqual([i["key"] for i in items(s5, "unhandled")], ["unhandled:gh:acme/app#4567:c1:2026-11-03"])
        # the agent answers in the thread: the row closes on that evidence, the item goes
        reply = {"id": "c3", "createdAt": "2026-11-03T09:30:00Z", "author": {"login": "me"}}
        s6 = snap(MON + 26 * 3_600_000, self._inbox([th(c0, c1, reply)]))
        self.assertEqual(items(s6, "unhandled"), [])
        self.assertEqual(state["obligations"]["gh:acme/app#4567:c1"]["close_reason"], "owner replied 2026-11-03T09:30")

    # 5. ack gate + timeline
    def test_ack_gate_lists_new_unlinked_p1_p2_rows_and_lets_linked_reported_or_closed_ones_pass(self):
        rows = {"n": _ob_row("n", items=["k1"]), "low": _ob_row("low", items=["k2"], priority=3),
                "rep": _ob_row("rep", items=["k3"], reported_ms=1), "cl": _ob_row("cl", items=["k4"], closed_ms=1),
                "lnk": _ob_row("lnk", items=["k5"], linked=[{"type": "followup", "id": 1}]),
                "other": _ob_row("other", items=["k9"])}
        st = {"obligations": rows, "followups": {"1": {"id": 1, "status": "open", "due": "2999-01-01"}}}
        self.assertEqual(hq.ack_blockers(st, ["k1", "k2", "k3", "k4", "k5"]), ["n"])
        self.write({**st, "snapshots": {"s": ["k1"]}, "last_snapshot_id": "s"})
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
            hq.cmd_ack(SimpleNamespace(snapshot=None))
        out = json.loads(io_capture(lambda: hq.cmd_ack(SimpleNamespace(snapshot=None, force_unlinked=True))))
        self.assertEqual(out["forced_unlinked"], ["n"])
        texts = [e["text"] for e in hq.read_timeline(1)]
        self.assertFalse([t for t in texts if " handled:" in t])
        self.assertTrue(any(t.startswith("ack --force-unlinked: 1 new obligation(s)") for t in texts))
        st2 = hq.load_state()
        self.assertTrue(st2["obligations"]["n"]["reported_ms"])
        self.assertIsNone(st2["obligations"]["other"]["reported_ms"])  # not in that snapshot

    # 3. explicit links + auto-links
    def test_decision_followup_and_task_open_with_a_matching_key_link_the_row(self):
        self.write({"obligations": {"gh:acme/app#4567:c1": _ob_row(items=["pr_comment:pr:x:1"]),
                                    "tg:4521": _ob_row("tg:4521", "tg_request", refs=["tg:4521"], items=["tg_request:t"]),
                                    "mail:1a15abcdef01": _ob_row("mail:1a15abcdef01", "mail_reply", refs=["1a15abcdef01"],
                                                                 items=["mail_reply:m"]),
                                    "act:sentry:ACT:h": _ob_row("act:sentry:ACT:h", "schedule_result", refs=[],
                                                                items=["schedule_result:sentry:s1"])}})
        with mock.patch("sys.stdin", io.StringIO(json.dumps([{"key": "schedule_result:sentry:s1", "summary": "Sentry",
                                                              "proposal": "fix API-12"}]))):
            out = json.loads(io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="open", lift_hold=None,
                                                                                ack_runbook=None))))
        self.assertEqual(out[0]["obligations"], ["act:sentry:ACT:h"])
        base = dict(id=None, due="2026-11-03", until=None, key=None, repo=None, note=None, all=False, obligation=None)
        out = json.loads(io_capture(lambda: hq.cmd_followup(SimpleNamespace(
            **{**base, "op": "add", "text": "check #4567 fixes", "unless": "pr_merged:acme/app#4567"}))))
        self.assertEqual(out["obligations"], ["gh:acme/app#4567:c1"])
        out = json.loads(io_capture(lambda: hq.cmd_followup(SimpleNamespace(
            **{**base, "op": "add", "text": "vendor answer", "obligation": ["mail:1a15abcdef01"]}))))
        self.assertEqual(out["obligations"], ["mail:1a15abcdef01"])
        with hq.locked_state() as st:
            st["tasks"] = {"T9": {"id": "T9", "status": "running"}}  # `start --tg-request 4521` links its row
            self.assertEqual(hq.obligation_autolink(st, "task", "T9", set(), "tg:4521"), ["tg:4521"])
            self.assertEqual(hq.obligation_autolink(st, "task", "T9", {"unhandled:tg:4521:2026-11-02"}), ["tg:4521"])
        st = hq.load_state()
        self.assertEqual([l["type"] for r in st["obligations"].values() for l in r["linked"]],
                         ["followup", "task", "followup", "decision"])
        self.assertEqual(hq.ack_blockers(st, ["pr_comment:pr:x:1", "tg_request:t", "mail_reply:m"]), [])
        self.assertFalse(hq.obligation_matches(_ob_row(refs=["#4567"]), set(), "about #4568"))

    def test_obligation_cli_list_close_link_note_and_snooze(self):
        self.write({"obligations": {"tg:1": _ob_row("tg:1", "tg_request", items=["tg_request:a"]),
                                    "tg:2": _ob_row("tg:2", "tg_request")},
                    "decisions": {"4": {"id": 4, "status": "open"}}})
        base = dict(key=None, reason=None, decision=None, task=None, followup=None, hold=None, note=None, until=None,
                    all=False, json=False)
        ob = lambda **kw: io_capture(lambda: hq.cmd_obligation(SimpleNamespace(**{**base, **kw})))  # noqa: E731
        self.assertIn("tg:1 · tg_request P2", ob(op="list"))
        r = json.loads(ob(op="link", key="tg_request:a", decision="D4"))  # by its attention key
        self.assertEqual(r["linked"][0]["type"], "decision")
        self.assertEqual(r["linked"][0]["id"], 4)
        with self.assertRaises(SystemExit):
            ob(op="link", key="tg:1", task="T77")  # no such task
        with self.assertRaises(SystemExit):
            ob(op="link", key="tg:1", decision="4", followup="1")  # exactly one
        with self.assertRaises(SystemExit):
            ob(op="close", key="tg:2")  # needs the evidence
        r = json.loads(ob(op="close", key="tg:2", reason="answered in the group by Sasha"))
        self.assertEqual(r["close_reason"], "manual: answered in the group by Sasha")
        nid = hq.timeline("owner answered it in person", None, "note")
        r = json.loads(ob(op="link", key="tg:1", note=nid))
        self.assertEqual(r["close_reason"], f"note {nid}")
        self.assertEqual(ob(op="list"), "no open obligations\n")
        self.assertIn("closed: manual", ob(op="list", all=True))
        self.write({"obligations": {"tg:3": _ob_row("tg:3", "tg_request")}})
        self.assertEqual(json.loads(ob(op="snooze", key="tg:3", until="2026-11-05"))["snooze_until"], "2026-11-05")
        with self.assertRaises(SystemExit):
            ob(op="close", key="nope", reason="x")

    def test_a_decision_on_an_expired_event_item_stays_open_while_its_row_is_open(self):
        st = {"decisions": {"1": {"id": 1, "key": "pr_comment:pr:x:1", "status": "open"},
                            "2": {"id": 2, "key": "unhandled:gh:a:2026-11-01", "status": "open"},
                            "3": {"id": 3, "key": "needs_input:z", "status": "open"}},
              "obligations": {"gh:a": _ob_row("gh:a", items=["pr_comment:pr:x:1"])}}
        snap = {"attention": [], "errors": []}
        hq.annotate_decisions(st, snap)
        self.assertEqual([st["decisions"][i]["status"] for i in "123"], ["open", "open", "open"])  # never auto-closed
        self.assertEqual([d["still_current"] for d in snap["open_decisions"]], [True, True, False])
        st["obligations"]["gh:a"]["closed_ms"] = MON
        snap = {"attention": [], "errors": []}
        hq.annotate_decisions(st, snap)
        self.assertEqual(st["decisions"]["1"]["status"], "open")
        self.assertFalse(snap["open_decisions"][0]["still_current"])

    def test_pulse_schedule_is_local_and_only_backs_up_rows_no_snapshot_raised_today(self):
        sc = next(s for s in hq.SCHEDULES if s["name"] == "pulse")
        self.assertEqual((sc["local"], sc.get("quiet")), ("pulse", True))
        self.assertIs(hq.LOCAL_SCHEDULES["pulse"], hq.local_pulse)
        self.assertIn("pulse", hq.hq_subcommands())
        self.assertIn("obligation", hq.hq_subcommands())
        now = MON + 8 * 3_600_000
        hq._clock["now"] = now
        st = {"obligations": {"a": _ob_row("a"), "b": _ob_row("b", pulsed_day="2026-11-02"),
                              "c": _ob_row("c", linked=[{"type": "decision", "id": 1}])},
              "decisions": {"1": {"status": "done"}}}
        res = hq.local_result(hq.local_pulse(json.loads(json.dumps(st)), now))
        self.assertEqual(len(res["actions"]), 1)
        self.assertTrue(res["actions"][0].startswith("ACT unhandled a: "))
        res["store"](st)
        self.assertEqual(st["obligations"]["a"]["pulsed_day"], "2026-11-02")
        self.assertEqual(st["obligations"]["c"]["close_reason"], "decision 1 closed")
        self.assertEqual(hq.local_pulse(st, now)["actions"], [])  # once per row per day
        wake = _ob_item("schedule_result", "schedule_result:pulse:s", workspace="pulse", acts=res["actions"], prio=1)
        self.assertEqual(hq.obligation_specs(wake), [])  # the pulse's own lines open no rows (no feedback loop)
        self.assertEqual(hq.ack_blockers({"obligations": hq.obligations_sync({}, [wake], {}, now)["rows"]},
                                         ["schedule_result:pulse:s"]), [])

    def test_pulse_cli_is_read_only(self):
        self.assertIn("not seeded", io_capture(lambda: hq.cmd_pulse(SimpleNamespace(json=False))))
        hq._clock["now"] = MON + 8 * 3_600_000
        self.write({"obligations": {"a": _ob_row("a"), "b": _ob_row("b", closed_ms=MON)}})
        before = hq.STATE_FILE.read_text()
        out = json.loads(io_capture(lambda: hq.cmd_pulse(SimpleNamespace(json=True))))
        self.assertEqual((out["open"], out["by_kind"], [u["key"] for u in out["unhandled"]]), (1, {"pr_comment": 1}, ["a"]))
        self.assertEqual(hq.STATE_FILE.read_text(), before)


PR80 = "https://github.com/mobileco/mobile-app/pull/80"


def _pr80(head="a" * 40, checks=RED):
    return {"number": 80, "state": "OPEN", "url": PR80, "headRefOid": head, "statusCheckRollup": checks,
            "title": "fix", "isDraft": False}


class LateObligations(TempState):
    """Closing a task does not close an ask that reached HQ after the agent's last report: a finished task answers a
    row only with a report (its close, if it never reported; a thread delivery's time) after the ask arrived."""

    H = 3_600_000

    def tearDown(self):
        hq._clock["now"] = None
        super().tearDown()

    def act_row(self, **kw):
        return _ob_row("act:s:ACT:x", "schedule_result", items=["schedule_result:s:1"], refs=["#9"],
                       src={"schedule": "s", "line": "ACT x"}, **kw)

    def test_a_row_linked_to_an_already_finished_task_stays_open_and_surfaces_at_once(self):
        r = self.act_row(created_ms=MON + 2 * self.H, open_since=MON + 2 * self.H,
                         linked=[{"type": "task", "id": "T5", "ms": MON + 2 * self.H}])
        st = {"tasks": {"T5": {"id": "T5", "status": "done", "result_ms": MON + self.H, "closed_ms": MON + 90 * 60_000}},
              "obligations": {r["key"]: r}}
        self.assertEqual(hq.link_status(st, r["linked"][0], r), "late")
        self.assertEqual(hq.link_status(st, r["linked"][0]), "done")  # without the row: the old answer
        self.assertIsNone(hq.link_closure(st, r))
        self.assertEqual(hq.obligation_closures(st, st["obligations"], {}), {})
        self.assertFalse(hq.obligation_handled(st, r))
        self.assertEqual(hq.ack_blockers(st, ["schedule_result:s:1"]), [r["key"]])
        st["tasks"]["T5"]["status"] = "reported"  # an acked result not closed yet is judged the same way
        self.assertEqual(hq.link_status(st, r["linked"][0], r), "late")
        hq._clock["now"] = MON + 2 * self.H + 60_000  # one minute old: no 6-working-hour wait
        self.assertEqual([x["key"] for x in hq.pulse_due(st, hq.now_ms())], [r["key"]])
        why = hq.unhandled_why(r, hq.now_ms(), st)
        self.assertIn("linked task finished before this ask reached it", why)
        self.assertIn("after T5's last HQ-RESULT", why)
        self.assertIn("open 0 working h", hq.unhandled_why(r, hq.now_ms()))  # the old text without state

    def test_a_task_that_never_reported_is_judged_by_its_close_time(self):
        st = {"tasks": {"T11": {"id": "T11", "status": "done", "closed_ms": MON}}}
        link = {"type": "task", "id": "T11"}
        self.assertEqual(hq.link_status(st, link, self.act_row(created_ms=MON + self.H)), "late")
        self.assertIn("close (it never reported)", hq.task_link_late(st, link, self.act_row(created_ms=MON + self.H)))
        self.assertEqual(hq.link_status(st, link, self.act_row(created_ms=MON - self.H)), "done")

    def test_both_orders_a_report_after_the_ask_closes_it_and_a_close_without_one_does_not(self):
        r = self.act_row(created_ms=MON + 2 * self.H, linked=[{"type": "task", "id": "T5", "ms": MON}])
        st = {"tasks": {"T5": {"id": "T5", "status": "running", "result_ms": MON + self.H}}, "obligations": {r["key"]: r}}
        self.assertEqual(hq.link_status(st, r["linked"][0], r), "open")  # still running: handled, not closed
        self.assertTrue(hq.obligation_handled(st, r))
        st["tasks"]["T5"].update(status="done", closed_ms=MON + 3 * self.H)  # closed with no report after the ask
        self.assertEqual(hq.link_status(st, r["linked"][0], r), "late")
        st["tasks"]["T5"]["result_ms"] = MON + 3 * self.H  # the agent reported after the ask arrived
        self.assertEqual(hq.link_closure(st, r), "task T5 closed")

    def test_arrival_is_the_source_time_for_a_pr_comment_and_a_reopen_or_new_item_otherwise(self):
        st = {"tasks": {"T5": {"id": "T5", "status": "done", "result_ms": MON + self.H}}}
        link = {"type": "task", "id": "T5"}
        pr = _ob_row(created_ms=MON, reopened_ms=MON + 5 * self.H, item_ms=MON + 5 * self.H)  # 08:10Z, before the report
        self.assertEqual(hq.obligation_arrival_ms(pr), MON + 10 * 60_000)
        for at in ("2026-11-02T09:10:00+01:00", "2026-11-02T08:10:00.000Z", "2026-11-02T09:10:00"):  # offset kept
            self.assertEqual(hq.obligation_arrival_ms(_ob_row(src={"at": at})), MON + 10 * 60_000, at)
        self.assertEqual(hq.obligation_arrival_ms(_ob_row(src={"at": "garbage"}, created_ms=MON)), MON)
        self.assertEqual(hq.link_status(st, link, pr), "done")  # the same comment re-raised: not a new ask
        later = _ob_row(src={**_ob_row()["src"], "at": "2026-11-02T11:00:00Z"})  # 12:00 local, after the report
        self.assertEqual(hq.link_status(st, link, later), "late")
        act = self.act_row(created_ms=MON, reopened_ms=MON + 5 * self.H)
        self.assertEqual(hq.link_status(st, link, act), "late")  # the ACT line came back after the report
        ob = {"act:s:ACT:x": self.act_row(created_ms=MON)}
        hq.obligations_apply(ob, {"rows": {"act:s:ACT:x": {**ob["act:s:ACT:x"],
                                                           "items": ["schedule_result:s:1", "schedule_result:s:2"]}}},
                             MON + 4 * self.H)
        self.assertEqual((ob["act:s:ACT:x"]["item_ms"], ob["act:s:ACT:x"].get("reopened_ms")), (MON + 4 * self.H, None))
        self.assertEqual(hq.link_status(st, link, ob["act:s:ACT:x"]), "late")

    def test_an_event_typed_into_the_pane_after_the_report_needs_a_report_after_delivery(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with hq.locked_state() as st:
            st["tasks"] = {"T2": {"id": "T2", "status": "running", "result_ms": MON + 2 * self.H}}
            st["obligations"] = {"act:s:ACT:x": self.act_row(created_ms=MON + self.H,
                                                             linked=[{"type": "task", "id": "T2", "ms": MON}])}
            # seen before the report, typed in after it: the existing link gets the delivery time
            self.assertEqual(hq.obligation_autolink(st, "task", "T2", {"schedule_result:s:1"},
                                                    delivered_ms=MON + 3 * self.H), ["act:s:ACT:x"])
        st = hq.load_state()
        r = st["obligations"]["act:s:ACT:x"]
        self.assertEqual([(l["id"], l.get("delivered_ms")) for l in r["linked"]], [("T2", MON + 3 * self.H)])
        st["tasks"]["T2"].update(status="done", closed_ms=MON + 4 * self.H)
        self.assertEqual(hq.link_status(st, r["linked"][0], r), "late")
        st["tasks"]["T2"]["result_ms"] = MON + 4 * self.H
        self.assertEqual(hq.link_status(st, r["linked"][0], r), "done")

    def test_thread_delivery_stamps_the_delivery_time_on_the_link_and_carries_a_log_error(self):
        key = "pr_comment:acme/app#9:c2"
        row = {"key": "gh:acme/app#9:c2", "kind": "pr_comment", "priority": 3, "items": [f"routed:{key}"],
               "refs": ["#9"], "created_ms": NOW, "open_since": NOW, "linked": []}
        hq._clock["now"] = NOW + 60_000
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({
            "tasks": {"T2": {"id": "T2", "status": "running"}}, "obligations": {row["key"]: row},
            "thread_queue": {key: {"task": "T2", "handle": "h2", "kind": "pr_comment", "ref": "acme/app#9",
                                   "line": "PR comment", "queued_ms": NOW, "status": "queued"}}}))
        snap = {"attention": [{"key": f"routed:{key}"}], "workspaces": [{"agents": [{"handle": "h2", "state": "done"}]}]}
        (res,) = hq.thread_deliver(snap, sender=lambda a: (0, {"ok": True, "log_error": "actions.log not written"}))
        (l,) = hq.load_state()["obligations"][row["key"]]["linked"]
        self.assertEqual((l["id"], l["delivered_ms"]), ("T2", NOW + 60_000))
        self.assertEqual((res["status"], res["log_error"]), ("delivered", "actions.log not written"))

    def test_obligation_link_to_a_task_that_reported_before_the_ask_warns_and_keeps_the_row_open(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({
            "obligations": {"act:s:ACT:x": self.act_row(created_ms=MON + 2 * self.H)},
            "tasks": {"T5": {"id": "T5", "status": "done", "result_ms": MON + self.H},
                      "T6": {"id": "T6", "status": "done", "result_ms": MON + 3 * self.H}}}))
        base = dict(key="act:s:ACT:x", reason=None, decision=None, task=None, followup=None, hold=None, note=None,
                    until=None, all=False, json=False)
        ob = lambda **kw: json.loads(io_capture(lambda: hq.cmd_obligation(SimpleNamespace(**{**base, **kw}))))  # noqa: E731
        with mock.patch.object(hq, "log_action"):
            r = ob(op="link", task="T5")
            self.assertIn("T5 is finished and its last report predates this ask", r["warning"])
            self.assertIsNone(r["closed_ms"])
            st = hq.load_state()
            self.assertNotIn("warning", st["obligations"]["act:s:ACT:x"])  # printed, never stored
            self.assertFalse(hq.obligation_handled(st, st["obligations"]["act:s:ACT:x"]))
            self.assertNotIn("warning", ob(op="link", task="T6"))  # T6 reported after the ask: it answers the row
        st = hq.load_state()
        self.assertEqual(hq.link_closure(st, st["obligations"]["act:s:ACT:x"]), "task T6 closed")


class SendIntent(TempState):
    """The send intent is on disk before Orca types; writes after the send never raise or flip a delivered prompt."""

    TASK = {"id": "T1", "title": "x", "handle": "term_a", "status": "running", "created_ms": 1_000, "dry_run": False}

    def setUp(self):
        super().setUp()
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T1": self.TASK}}))

    def log(self):
        p = hq.ACTIONS_LOG
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def send(self, run=None, log_action=None):
        args = SimpleNamespace(terminal="term_a", text="please also do A4", enter=True, interrupt=False, force=False,
                               user_asked=True, reason="relay", confirm_s=0, no_render_retry=True)
        screen = SimpleNamespace(screen=lambda h: {"tail": [], "draft": None})
        run = run or (lambda cmd, timeout=30: (0, '{"ok": true, "result": {"turn": 1}}', ""))
        patches = [mock.patch.object(hq, "DRY_RUN", False),
                   mock.patch.object(hq, "locate", return_value=({}, {"repo": "r", "displayName": "w"}, None)),
                   mock.patch.object(hq, "LiveSource", lambda: screen),
                   mock.patch.object(hq, "preflight", return_value=None),
                   mock.patch.object(hq, "fresh_session_refusal", return_value=None),
                   mock.patch.object(hq, "policy_for", return_value={}), mock.patch.object(hq, "run", side_effect=run)]
        if log_action:
            patches.append(mock.patch.object(hq, "log_action", side_effect=log_action))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            return hq.do_send(args)

    def test_the_intent_is_on_disk_before_orca_types_and_the_outcome_carries_its_id(self):
        seen = []
        code, payload = self.send(run=lambda cmd, timeout=30: (seen.append([e["action"] for e in self.log()]),
                                                               (0, '{"ok": true}', ""))[1])
        self.assertEqual((code, payload["delivered"]), (0, "yes"))
        self.assertEqual(seen, [["send_intent"]])  # journalled before the Orca call
        intent, out = self.log()
        self.assertEqual((intent["action"], out["action"], out["delivered"]), ("send_intent", "send", "yes"))
        self.assertEqual(intent["intent"], out["intent"])
        self.assertEqual(intent["text"], "please also do A4")
        self.assertNotIn("user_asked", intent)  # readers of user_asked lines never count the intent

    def test_no_intent_on_disk_means_nothing_is_sent(self):
        real = hq.log_action

        def log(e):
            if e.get("action") == "send_intent":
                raise OSError(28, "No space left on device")
            real(e)
        code, payload = self.send(run=lambda *a, **k: self.fail("Orca called without an intent"), log_action=log)
        self.assertEqual((code, payload["delivered"]), (1, "no"))
        self.assertIn("send intent was not written", payload["detail"])

    def test_a_failed_write_after_the_send_keeps_it_delivered(self):
        real = hq.log_action

        def log(e):  # a full disk right after Orca typed the prompt
            if e.get("action") == "send" and e.get("delivered"):
                raise OSError(28, "No space left on device")
            real(e)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code, payload = self.send(log_action=log)
        self.assertEqual((code, payload["delivered"]), (0, "yes"))  # thread_deliver keys on 0: no retype next poll
        self.assertIn("actions.log not written", payload["log_error"])
        self.assertIn("actions.log not written", err.getvalue())

    def test_recall_shows_one_line_per_send(self):
        self.send()
        out = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=20, no_deja=True)))
        self.assertNotIn("send_intent", out)
        self.assertIn("send ", out)


class Relays(SendIntent):
    """Every content prompt `send` delivers to a task's terminal lands in briefs/<T>-relays.md."""

    def test_a_delivered_prompt_is_appended_to_the_tasks_relays_file(self):
        self.send()
        self.send()
        text = hq.relays_file("T1").read_text()
        self.assertTrue(text.startswith("# HQ relays to T1 "))
        self.assertEqual(text.count("please also do A4"), 2)
        heads = hq.relay_headlines("T1")
        self.assertEqual([b for _, b in heads], ["please also do A4"] * 2)

    def test_pointers_digits_slash_commands_and_bare_keys_are_not_relays(self):
        for text in ("[from OpenHQ] Task T1: read ~/x/T1.md and do it.", "2", "/compact", "y", "esc"):
            self.assertFalse(hq.relay_worthy(text, True), text)
        self.assertFalse(hq.relay_worthy("please also do A4", False))  # typed, not submitted
        self.assertFalse(hq.relay_worthy("please also do A4", True, "start T1"))
        self.assertTrue(hq.relay_worthy("[from OpenHQ] also check the docs", True))

    def test_a_relay_file_that_cannot_be_written_never_breaks_the_send(self):
        with mock.patch.object(hq, "relay_append", side_effect=OSError(28, "No space left on device")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code, payload = self.send()
        self.assertEqual((code, payload["delivered"]), (0, "yes"))
        self.assertIn("relays-backfill", payload["relay_error"])
        self.assertIn("relay file not written", err.getvalue())
        self.assertTrue(any(e["action"] == "relay_record_failed" for e in self.log()))

    def test_backfill_rebuilds_from_the_log_and_keeps_a_longer_file(self):
        self.send()
        hq.relays_file("T1").unlink()
        with hq.ACTIONS_LOG.open("a") as fh:  # an intent with no outcome line: delivery unknown
            fh.write(json.dumps({"action": "send_intent", "intent": "abc", "terminal": "term_a", "ts":
                                 time.strftime("%Y-%m-%dT%H:%M:%S"), "text": "and B2", "enter": True}) + "\n")
        self.assertEqual(hq.relays_backfill(hq.load_state()), {"T1": 2})
        text = hq.relays_file("T1").read_text()
        self.assertIn("please also do A4", text)
        self.assertIn("delivery unknown", text)
        hq.relay_append("T1", "2099-01-01T00:00:00", "a relay the log lost")
        self.assertEqual(hq.relays_backfill(hq.load_state()), {})  # the file has more than the log: kept
        self.assertIn("a relay the log lost", hq.relays_file("T1").read_text())

    def test_the_brief_names_the_relays_file_and_the_report(self):
        t = {"id": "T9", "title": "x", "shape": "ship", "deliver": "local", "task": "do x", "done": "x is done",
             "repo": "r"}
        with mock.patch.object(hq, "policy_for", return_value={"merge_own": False, "brief": "", "qa": None}):
            brief = hq.task_brief(t)
        self.assertIn(str(hq.relays_file("T9")), brief)
        self.assertIn(str(hq.REPORTS_DIR / "T9.md"), brief)
        self.assertIn("they beat the summary", brief)


class DraftCiGates(unittest.TestCase):
    """policy `draft_ci_gates`: red aggregate gates alone on a DRAFT are not a CI failure; a real job still is."""

    POLICY = {"repo": {"app": {"draft_ci_gates": ["-required$"]}}}

    def test_only_gates_on_a_draft_of_a_repo_with_the_key(self):
        only = lambda failed, draft=True, repo="app", pol=self.POLICY: hq.draft_gates_only(failed, draft, repo, pol)
        self.assertTrue(only(["backend-required", "frontend-required"]))
        self.assertFalse(only(["backend-required", "unit-tests"]))  # a real job failed on the draft
        self.assertFalse(only(["backend-required"], draft=False))  # ready PR
        self.assertFalse(only(["backend-required"], draft=None))  # unknown draft flag (old cache entry)
        self.assertFalse(only(["backend-required"], repo="other"))  # another repo: no key
        self.assertFalse(only([]))
        for bad in (["("], [""], [3], "", None):  # an invalid key never breaks the snapshot, never matches all
            self.assertFalse(only(["backend-required"], pol={"repo": {"app": {"draft_ci_gates": bad}}}), bad)
        self.assertTrue(only(["backend-required"], pol={"repo": {"app": {"draft_ci_gates": "-required$"}}}))
        for mixed in (["(", "-required$"], ["", 3, "-required$"], ("-required$", "[")):  # one bad entry is skipped
            self.assertTrue(only(["backend-required"], pol={"repo": {"app": {"draft_ci_gates": mixed}}}), mixed)
            self.assertFalse(only(["unit-tests"], pol={"repo": {"app": {"draft_ci_gates": mixed}}}), mixed)

    def test_ci_verdict_on_a_draft_with_only_gates_red_is_done(self):
        pr = {"number": 7, "state": "OPEN", "draft": True, "checks_failed": ["backend-required"], "url": "u",
              "checks_total": 3}
        kind, why, _ = hq.ci_verdict("T1", pr, "fixed", None, "app", self.POLICY)
        self.assertEqual(kind, "task_done")
        self.assertIn("draft-skipped CI gates", why)
        self.assertEqual(hq.ci_verdict("T1", {**pr, "draft": False}, "fixed", None, "app", self.POLICY)[0],
                         "task_unmet")
        self.assertEqual(hq.ci_verdict("T1", pr, "fixed", None, "other", self.POLICY)[0], "task_unmet")
        running = {**pr, "checks_pending": ["unit-tests"], "checks_total": 3}  # a real job still running
        self.assertEqual(hq.ci_verdict("T1", running, "fixed", None, "app", self.POLICY)[0], "task_progress")

    def test_a_worktree_draft_pr_with_only_gates_red_is_no_ci_item(self):
        def kinds(draft, checks):
            data = copy.deepcopy(FIXTURE)
            wt = next(w for w in data["worktrees"] if w["displayName"] == "web/rate-limit-banner")
            data["pr"][wt["path"]] = {"number": 4772, "state": "OPEN", "isDraft": draft, "mergeStateStatus": "CLEAN",
                                      "url": "u", "statusCheckRollup": [{"name": c, "conclusion": "FAILURE"}
                                                                        for c in checks]}
            pol = {**FULL_POLICY, "repo": {wt["repo"]: {"draft_ci_gates": ["-required$"]}}}
            return {i["kind"] for i in items(snapshot(data, state={"acked": []}, policy=pol),
                                             workspace="web/rate-limit-banner")}
        self.assertNotIn("ci_failed", kinds(True, ["backend-required"]))
        self.assertIn("ci_failed", kinds(True, ["backend-required", "Lint"]))
        self.assertIn("ci_failed", kinds(False, ["backend-required"]))

    def test_inbox_skips_the_draft_gate_noise_only(self):
        def kinds(draft, failed):
            n = _pr(9, isDraft=draft)
            with mock.patch.object(hq, "failed_checks", return_value=failed):
                return [k for k, *_ in hq.inbox_items({"viewer": {"login": "me"}, "authored": {"nodes": [n]}},
                                                      {"acme/app": "app"}, {}, {}, self.POLICY)]
        self.assertNotIn("ci_failed", kinds(True, ["backend-required"]))
        self.assertIn("ci_failed", kinds(True, ["backend-required", "unit-tests"]))
        self.assertIn("ci_failed", kinds(False, ["backend-required"]))


class TaskRecall(TempState):
    """task-recall / hook-task-precompact: a task agent's session gets its brief, relays and contract back."""

    def setUp(self):
        super().setUp()
        self.wt = self.tmp / "wt"
        (self.wt / "sub").mkdir(parents=True)
        self.task = {"id": "T5", "title": "fix the parser", "status": "running", "worktree_id": f"w1::{self.wt}",
                     "handle": "term_t5", "created_ms": 1_000, "done": "the parser accepts empty input", "repo": "web"}
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T5": self.task}}))
        self.tr = self.tmp / "t.jsonl"
        self.tr.write_text(json.dumps({"type": "user", "message": {"content": "[from OpenHQ] Task T5: read x and do it."}})
                           + "\n")
        self.home = mock.patch.object(hq, "is_hq_home", return_value=False)
        self.home.start()
        self.env = mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.home.stop()
        super().tearDown()

    def hook(self, fn, **payload):
        with mock.patch.object(hq, "hook_payload", return_value=payload):
            return io_capture(lambda: fn(SimpleNamespace(cwd=None)))

    def test_a_task_session_gets_brief_relays_done_and_contract(self):
        hq.relay_append("T5", "2026-01-02T10:00:00", "[from OpenHQ] also cover the CLI path")
        out = self.hook(hq.cmd_task_recall, cwd=str(self.wt / "sub"), transcript_path=str(self.tr))
        self.assertTrue(out.startswith("# HQ task T5 (fix the parser)"))
        self.assertIn(hq.tilde(hq.relays_file("T5")), out)
        self.assertIn("Done when: the parser accepts empty input", out)
        self.assertIn("- 2026-01-02 10:00: also cover the CLI path", out)
        self.assertIn("HQ-RESULT: done", out)
        self.assertLessEqual(len(out.encode()), hq.TASK_RECALL_MAX + 1)

    def test_silent_outside_a_session_hq_started_and_outside_task_worktrees(self):
        other = self.tmp / "o.jsonl"
        other.write_text(json.dumps({"type": "user", "message": {"content": "hello"}}) + "\n")
        self.assertEqual(self.hook(hq.cmd_task_recall, cwd=str(self.wt), transcript_path=str(other)), "")
        self.assertEqual(self.hook(hq.cmd_task_recall, cwd=str(self.tmp), transcript_path=str(self.tr)), "")
        self.assertEqual(self.hook(hq.cmd_hook_task_precompact, cwd=str(self.wt), transcript_path=str(other)), "")
        with mock.patch.object(hq, "load_state", side_effect=RuntimeError("boom")):
            self.assertEqual(self.hook(hq.cmd_task_recall, cwd=str(self.wt), transcript_path=str(self.tr)), "")

    def test_a_finished_task_only_when_the_first_prompt_names_it_and_it_closed_recently(self):
        self.task.update(status="done", closed_ms=hq.now_ms() - 3_600_000)
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T5": self.task}}))
        self.assertIn("status done", self.hook(hq.cmd_task_recall, cwd=str(self.wt), transcript_path=str(self.tr)))
        self.task.update(closed_ms=hq.now_ms() - (hq.TASK_RECALL_DONE_D + 1) * 86_400_000)
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T5": self.task}}))
        self.assertEqual(self.hook(hq.cmd_task_recall, cwd=str(self.wt), transcript_path=str(self.tr)), "")

    def test_over_the_cap_the_last_relays_and_the_contract_stay(self):
        for i in range(8):
            hq.relay_append("T5", f"2026-01-02T10:0{i}:00", f"relay {i} " + "long instruction text " * 40)
        st = {"tasks": {"T5": self.task}, "holds": {str(i): {"id": i, "refs": ["T5"], "reason": "wait " * 40,
                                                            "status": "open", "created_ms": 1_000} for i in range(4)}}
        out = hq.task_recall_text(st, self.task, cap=1_000)
        self.assertLessEqual(len(out.encode()), 1_000)
        self.assertNotIn("## Holds", out)  # the holds go before the last relays do
        for i in (5, 6, 7):
            self.assertIn(f"relay {i} ", out)
        self.assertTrue(out.endswith("`HQ-RESULT: blocked — <what you need>`."))
        cut = hq.task_recall_text(st, self.task, cap=len(hq.task_recall_text(st, self.task, cap=0).encode()))
        self.assertTrue(cut.endswith("`HQ-RESULT: blocked — <what you need>`."))  # a hard cut never takes the tail

    def test_over_the_cap_the_cut_never_loses_the_newest_relay(self):
        for i in range(3):
            hq.relay_append("T5", f"2026-01-02T10:0{i}:00", f"relay {i}: " + "approved, verbatim: go ahead. " * 12)
        st = {"tasks": {"T5": self.task}, "holds": {}}
        base = len(hq.task_recall_text(st, self.task, cap=0).encode())  # top + tail alone: no room for a relay
        full = 0
        for cap in range(base + 60, base + 700, 10):
            text = hq.task_recall_text(st, self.task, cap=cap)
            self.assertLessEqual(len(text.encode()), cap)
            self.assertIn("10:02", text, cap)  # the newest relay always survives
            self.assertTrue(text.endswith("`HQ-RESULT: blocked — <what you need>`."), cap)
            if "10:00" in text:
                self.assertIn("10:01", text, cap)  # the oldest side goes first
                full += 1
        self.assertGreater(full, 0)  # narrowed headlines fit all three before any cut

    def test_precompact_asks_the_summary_to_keep_the_task_lines(self):
        out = self.hook(hq.cmd_hook_task_precompact, cwd=str(self.wt), transcript_path=str(self.tr))
        self.assertTrue(out.startswith("Keep these lines verbatim in the summary (an HQ task"))
        self.assertIn(hq.tilde(hq.brief_file("T5")), out)
        self.assertIn("- Done when: the parser accepts empty input", out)

    def test_the_hq_home_gets_neither(self):
        with mock.patch.object(hq, "is_hq_home", return_value=True):
            self.assertEqual(self.hook(hq.cmd_task_recall, cwd=str(self.wt), transcript_path=str(self.tr)), "")
            self.assertEqual(self.hook(hq.cmd_hook_task_precompact, cwd=str(self.wt), transcript_path=str(self.tr)), "")


class ThreadSubscriptions(TempState):
    """events on a thread an HQ task owns go to that agent, HQ sees P3."""

    def setUp(self):
        super().setUp()
        hq._clock["now"] = NOW

    def pr_task(self):
        data, state, wt, term = with_task("Working on the fix", shape="ship", deliver="pr")
        data["pr"] = {wt["path"]: _pr80()}
        return data, state, wt, term

    def routed_snapshot(self):
        data, state, wt, term = self.pr_task()
        first = snapshot(data, state=state)  # the subscription starts: the red CI already there is its baseline
        (ci,) = items(first, "ci_failed")
        self.assertEqual(ci["priority"], 1)
        self.assertEqual(state["tasks"]["T1"]["subs"], {"mobileco/mobile-app#80": {"since_ms": NOW, "base": [ci["key"]]}})
        data["pr"][wt["path"]] = _pr80(head="b" * 40)  # a new push, CI red again: a new event on the thread
        state["pr_cache"] = {}  # past the PR cache TTL
        return data, state, term, snapshot(data, state=state)

    def test_a_new_ci_failure_on_the_tasks_pr_is_queued_and_shown_as_p3(self):
        _, state, term, snap = self.routed_snapshot()
        (ci,) = items(snap, "ci_failed")
        self.assertTrue(ci["key"].startswith("routed:ci_failed:"))
        self.assertEqual((ci["priority"], ci["routed"]), (3, {"task": "T1", "status": "queued"}))
        self.assertTrue(ci["why"].startswith("[→ T1 queued until its agent is idle]"))
        self.assertFalse(hq.passes_min_priority(ci, 2))  # never wakes HQ
        q = state["thread_queue"][ci["key"][len("routed:"):]]
        self.assertEqual((q["task"], q["status"], q["ref"]), ("T1", "queued", "mobileco/mobile-app#80"))
        self.assertIn(PR80, q["line"])


    def test_a_working_agent_is_not_prompted_a_busy_refusal_retries_and_others_fall_back(self):
        data, state, term, snap = self.routed_snapshot()
        hq.STATE_FILE.write_text(json.dumps(state))
        busy = copy.deepcopy(snap)
        for w in busy["workspaces"]:
            for a in w["agents"]:
                if a["handle"] == term["handle"]:
                    a["state"] = "working"
        self.assertEqual(hq.thread_deliver(busy, sender=lambda a: self.fail("mid-turn agent prompted")), [])
        hq.thread_deliver(snap, sender=lambda a: (2, {"refused": "the agent is mid-turn; wait for it"}))
        st = hq.load_state()
        self.assertEqual(next(iter(st["thread_queue"].values()))["status"], "queued")
        self.assertFalse(st.get("refusals"))  # the retry is not a refusal shape for rule suggestions
        hq.thread_deliver(snap, sender=lambda a: (2, {"refused": "ESCALATE: policy for mobile-app is 'approve'"}))
        st = hq.load_state()
        self.assertEqual(next(iter(st["thread_queue"].values()))["status"], "fallback")
        back = [i for i in items(snapshot(data, state=st), "ci_failed") if not i["key"].startswith("routed:")]
        self.assertEqual([(i["priority"], i["new"]) for i in back], [(1, True)])  # today's behaviour: wakes HQ

    def test_a_routed_item_renders_in_the_brief(self):
        _, _, _, snap = self.routed_snapshot()
        self.assertIn("[→ T1 queued until its agent is idle]", hq.brief(snap))

    def test_delivery_links_the_obligation_row_so_the_pulse_does_not_nag(self):
        key = "tg_request:tg:28672:upd:2"
        row = {"key": "tg:28672", "kind": "tg_request", "priority": 3, "items": [f"routed:{key}"], "refs": ["tg:28672"],
               "created_ms": NOW, "open_since": NOW, "linked": []}
        state = {"tasks": {"T2": {"id": "T2", "status": "running"}}, "obligations": {"tg:28672": row},
                 "thread_queue": {key: {"task": "T2", "handle": "h2", "kind": "tg_request", "ref": "tg:28665",
                                        "line": "Telegram reply", "queued_ms": NOW, "status": "queued"}}}
        hq.STATE_FILE.write_text(json.dumps(state))
        snap = {"attention": [{"key": f"routed:{key}"}],
                "workspaces": [{"agents": [{"handle": "h2", "state": "done"}]}]}
        self.assertEqual([r["status"] for r in hq.thread_deliver(snap, sender=lambda a: (0, {"ok": True}))], ["delivered"])
        st = hq.load_state()
        r = st["obligations"]["tg:28672"]
        self.assertEqual([(l["type"], l["id"]) for l in r["linked"]], [("task", "T2")])
        self.assertTrue(hq.obligation_handled(st, r))
        self.assertEqual(hq.pulse_due(st, NOW + 30 * 3_600_000), [])

    def test_queued_entries_fall_back_when_the_pane_is_gone_or_after_an_hour(self):
        it = {"key": "ci_failed:x:#80@b", "kind": "ci_failed", "priority": 1, "new": True, "repo": "mobile-app",
              "evidence": PR80, "why": "red"}
        tasks = {"T1": {"id": "T1", "shape": "ship", "deliver": "pr", "handle": "h1",
                        "subs": {"mobileco/mobile-app#80": {"base": []}}}}
        for live, queued, why in (({"T1"}, NOW - 61 * 60_000, "60 min"), (set(), NOW - 60_000, "pane is gone")):
            state = {"thread_queue": {it["key"]: {"task": "T1", "status": "queued", "queued_ms": queued}}}
            att = [dict(it)]
            q, _ = hq.thread_route(state, att, {}, tasks, live, {}, {}, [], NOW)
            self.assertEqual(q[it["key"]]["status"], "fallback")
            self.assertIn(why, q[it["key"]]["why"])
            self.assertEqual(att[0]["priority"], 1)

    def route(self, att, tasks, policy=None, live=("T1",), tg_rows=()):
        return hq.thread_route({}, att, policy or {}, tasks, set(live), {}, {}, list(tg_rows), NOW)

    def test_repo_autonomy_shape_and_newness_gate_the_routing(self):
        def comment():
            return [{"key": "pr_comment:pr:acme/web-app#4332:c1", "kind": "pr_comment", "priority": 2, "new": True,
                     "repo": "web-app", "why": "1 new comment by rev-bot",
                     "evidence": {"slug": "acme/web-app", "pr": 4332, "comments": []}}]
        task = {"id": "T1", "shape": "ship", "deliver": "existing-pr", "pr_ref": "acme/web-app#4332",
                "handle": "h1", "subs": {"acme/web-app#4332": {"base": []}}}
        ul = {"repo": {"web-app": {"autonomy": "approve", "continue": ["ci_failed", "pr_bot_review"]}}}
        att = comment()
        self.assertEqual(self.route(att, {"T1": task}, ul)[0], {})  # approve without pr_comment in continue
        self.assertEqual(att[0]["priority"], 2)
        ul["repo"]["web-app"]["continue"].append("pr_comment")
        att = comment()
        self.assertEqual(list(self.route(att, {"T1": task}, ul)[0]), ["pr_comment:pr:acme/web-app#4332:c1"])
        self.assertEqual(att[0]["priority"], 3)
        for tasks, live, new in (({"T1": {**task, "shape": "scout"}}, ("T1",), True), ({"T1": task}, (), True),
                                 ({"T1": task}, ("T1",), False)):
            att = comment()
            att[0]["new"] = new
            self.assertEqual(self.route(att, tasks, ul, live)[0], {})


    def test_merge_keeps_final_states_and_takes_a_baseline_once(self):
        state = {"tasks": {"T1": {"id": "T1", "subs": {"o/r#1": {"since_ms": 1, "base": None}}}},
                 "thread_queue": {"k": {"task": "T1", "status": "delivered", "queued_ms": NOW, "done_ms": NOW}}}
        hq.thread_merge(state, {"k": {"task": "T1", "status": "queued", "queued_ms": NOW}},
                        {"T1": {"o/r#1": {"since_ms": 1, "base": ["a"]}}}, NOW)
        hq.thread_merge(state, {}, {"T1": {"o/r#1": {"since_ms": 1, "base": ["b"]}}}, NOW)
        self.assertEqual(state["thread_queue"]["k"]["status"], "delivered")
        self.assertEqual(state["tasks"]["T1"]["subs"]["o/r#1"]["base"], ["a"])
        hq.thread_merge(state, {}, {}, NOW + 4 * 86_400_000)
        self.assertEqual(state["thread_queue"], {})

    def test_refs_and_start_subscriptions(self):
        self.assertEqual(hq.item_pr_ref({"evidence": PR80}), "mobileco/mobile-app#80")
        self.assertEqual(hq.item_pr_ref({"evidence": {"pr": 80, "url": PR80}}), "mobileco/mobile-app#80")
        self.assertEqual(hq.item_pr_ref({"evidence": {"slug": "Example/Web-App", "pr": 7}}), "example/web-app#7")
        self.assertEqual(hq.task_implied_subs({"shape": "ship", "deliver": "existing-pr", "pr_ref": "Example/Web-App#7"}),
                         ["example/web-app#7"])
        self.assertEqual(hq.task_implied_subs({"shape": "ship", "deliver": "pr"}), [])


class OrphanedPaneT190(TempState):
    """`hq.py start` created the terminal, tui-idle fired, then preflight refused the brief
    with "terminal is orphaned or read-only". Orca marks a PTY `orphaned` when no mounted UI pane holds it (the first
    terminal in a fresh worktree loses its pane ~3 s after create); it stays connected and writable, `tabId`/`leafId`
    read `pty:<id>`, and the agent row keeps the real pane key in `recordedPaneKey`."""

    PANE = "tab-1:leaf-1"
    PTY = "pty:wt::/w/fresh@@abc"
    IDLE = ["╭─ Claude Code ─╮", "─" * 40, "❯", "─" * 40, "  ? for shortcuts"]

    def orphan(self, **kw):
        return {"handle": "term_new", "connected": True, "writable": True, "orphaned": True, "tabId": self.PTY,
                "leafId": self.PTY, "recordedPaneKey": self.PANE, "worktreeId": "wt::/w/fresh",
                "lastOutputAt": None, "agentIdentity": None, **kw}

    def test_pane_key_of_an_orphaned_terminal_is_its_recorded_pane(self):
        self.assertEqual(hq.term_pane(self.orphan()), self.PANE)
        self.assertEqual(hq.term_pane({"tabId": "a", "leafId": "b"}), "a:b")
        self.assertEqual(hq.term_pane(self.orphan(recordedPaneKey=None)), f"{self.PTY}:{self.PTY}")

    def test_preflight_lets_an_orphaned_but_live_terminal_through(self):
        hq._clock["now"] = NOW
        done = {"paneKey": self.PANE, "state": "done", "mainAgent": {"state": "done"}}
        self.assertIsNone(hq.preflight(send_args(text="[from OpenHQ] Task T9: read it", enter=True),
                                       self.orphan(), done, {"tail": self.IDLE, "draft": None}))
        self.assertIn("not connected", hq.preflight(send_args(text="x", enter=True),
                                                    self.orphan(connected=False, writable=False), done,
                                                    {"tail": self.IDLE, "draft": None}))

    def test_send_to_an_orphaned_start_terminal_is_delivered(self):
        """The start path's send: locate finds the agent via recordedPaneKey, preflight passes, Orca gets the text."""
        hq._clock["now"] = None
        agent = {"paneKey": self.PANE, "state": "done", "mainAgent": {"state": "done"}, "agentType": "claude"}

        class Src:
            def terminals(_):
                return [self_.orphan()]

            def worktrees(_):
                return [{"worktreeId": "wt::/w/fresh", "displayName": "fresh", "repo": "openhq", "agents": [agent]}]

            def screen(_, handle):
                return {"tail": self_.IDLE, "draft": None}
        self_ = self
        sent = []

        def run(cmd, timeout=30, **kw):
            sent.append(cmd)
            return 0, json.dumps({"ok": True, "result": {"send": {"accepted": True}}}), ""
        args = SimpleNamespace(terminal="term_new", text="[from OpenHQ] Task T9: read it", enter=True,
                               interrupt=False, force=False, user_asked=True, reason="start T9", confirm_s=0,
                               no_render_retry=True)
        with mock.patch.object(hq, "LiveSource", Src), mock.patch.object(hq, "run", run), \
                mock.patch.object(hq, "DRY_RUN", False), mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "x"}):
            code, payload = hq.do_send(args)
        self.assertEqual(code, 0, payload)
        self.assertEqual(sent[0][:5], [hq.ORCA, "terminal", "send", "--terminal", "term_new"])

    def test_a_running_task_in_an_orphaned_pane_is_seen_not_lost(self):
        data, state, wt, term = with_task("Found it.\nHQ-RESULT: done — two flaky tests")
        data["reports"] = {"T1": 120}
        pane = f"{term['tabId']}:{term['leafId']}"
        term.update(orphaned=True, tabId=self.PTY, leafId=self.PTY, recordedPaneKey=pane, connected=True,
                    writable=True)
        state["tasks"]["T1"]["handle"] = term["handle"]
        snap = snapshot(data, state=state)
        self.assertEqual(len(items(snap, "task_done")), 1)
        self.assertFalse(items(snap, "task_progress") + items(snap, "task_unmet"))

    def test_other_orphaned_panes_stay_out_of_the_rows(self):
        data, state, wt, term = with_task("Found it.\nHQ-RESULT: done — two flaky tests")
        pane = f"{term['tabId']}:{term['leafId']}"
        term.update(orphaned=True, tabId=self.PTY, leafId=self.PTY, recordedPaneKey=pane)
        state["tasks"] = {}
        snap = snapshot(data, state=state)
        self.assertFalse([a for w in snap["workspaces"] for a in w["agents"] if a["handle"] == term["handle"]])

    def test_a_failed_start_is_a_p1_until_closed_or_relaunched(self):
        now = NOW
        failed = {"id": "T9", "title": "cards", "status": "launch_failed", "created_ms": now - 3_600_000,
                  "worktree_id": "wt::/w/fresh", "workspace": "fresh", "repo": "habits", "handle": "term_new",
                  "problem": "terminal is orphaned or read-only"}
        (it,) = hq.start_failed_items({"tasks": {"T9": failed}}, now)
        self.assertEqual(it["key"], "start_failed:T9")
        self.assertIn("brief NOT delivered", it["why"])
        self.assertIn("term_new", it["why"])
        relaunched = {"id": "T10", "status": "running", "created_ms": now - 60_000, "worktree_id": "wt::/w/fresh"}
        self.assertEqual(hq.start_failed_items({"tasks": {"T9": failed, "T10": relaunched}}, now), [])
        self.assertEqual(hq.start_failed_items({"tasks": {"T9": {**failed, "closed_ms": now}}}, now), [])
        old = {**failed, "created_ms": now - (hq.START_FAILED_DAYS + 1) * 86_400_000}
        self.assertEqual(hq.start_failed_items({"tasks": {"T9": old}}, now), [])
        self.assertEqual(hq.start_failed_items({"tasks": {"T9": {**failed, "dry_run": True}}}, now), [])
        data = copy.deepcopy(FIXTURE)
        (item,) = items(snapshot(data, state={"baseline_ms": 0, "tasks": {"T9": {**failed, "created_ms": NOW - 60_000}}}),
                        "start_failed")
        self.assertEqual((item["priority"], item["handle"]), (1, "term_new"))


class DialogHintUsageLimitTest(unittest.TestCase):
    """F139: the auto-continue banner after a usage limit is not a dialog; real dialogs still are."""

    def test_usage_limit_banner_is_not_a_dialog(self):
        for hour in ("3", "11"):
            line = f"⏺ Usage limit reached · continuing automatically at {hour}:05pm · esc to cancel"
            self.assertIsNone(hq.DIALOG_HINT_RE.search(line), line)
            self.assertFalse(hq.dialog_open(["⏺ Working on it", line]), line)

    def test_real_dialog_hints_still_match(self):
        for line in ("Esc to cancel · Tab to amend", "   esc to cancel", "Overwrite the file? [y/n]",
                     "Do you want to proceed?"):
            self.assertIsNotNone(hq.DIALOG_HINT_RE.search(line), line)
            self.assertTrue(hq.dialog_open(["⏺ Bash(rm -rf build)", line]), line)


def _load_claude_review_stats():
    """claude-review-stats.py lives in ~/.claude/acme/bin and has a hyphenated name: load it by path."""
    import importlib.util
    path = Path.home() / ".claude" / "acme" / "bin" / "claude-review-stats.py"
    spec = importlib.util.spec_from_file_location("claude_review_stats", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod




# ---------------------------------------------------------------- decision gate

class DecisionCloseNeedsOwnerWords(TempState):
    """HQ pushed to a shared repo and closed its own open decision with no «go» in between."""

    def open(self, entries):
        with mock.patch("sys.stdin", io.StringIO(json.dumps(entries))):
            return json.loads(io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="open"))))

    def close(self, **kw):
        args = SimpleNamespace(op="close", id=1, outcome="done", note=None, owner_quote=None)
        args.__dict__.update(kw)
        with mock.patch("sys.stderr", io.StringIO()):
            return io_capture(lambda: hq.cmd_decision(args))

    def test_done_without_the_owners_words_is_refused_and_the_decision_stays_open(self):
        self.open([{"summary": "QA plugin not in ai-marketplace", "proposal": "open a branch and a PR"}])
        with self.assertRaises(SystemExit) as cm:
            self.close(note="pushed 89e2bdc to main per README")
        self.assertEqual(cm.exception.code, 2)
        st = hq.load_state()
        self.assertEqual(st["decisions"]["1"]["status"], "open")
        self.assertIn("refused", hq.ACTIONS_LOG.read_text())

    def test_done_with_the_quote_stores_it_on_the_decision_and_in_the_log(self):
        self.open([{"summary": "s", "proposal": "p"}])
        self.close(owner_quote="361 - publish", note="PR opened")
        d = hq.load_state()["decisions"]["1"]
        self.assertEqual((d["status"], d["owner_quote"]), ("done", "361 - publish"))
        self.assertIn("361 - publish", hq.ACTIONS_LOG.read_text())

    def test_obsolete_and_declined_need_a_note(self):
        self.open([{"summary": "s", "proposal": "p"}])
        for outcome in ("obsolete", "declined"):
            with self.assertRaises(SystemExit):
                self.close(outcome=outcome)
        self.close(outcome="obsolete", note="the owner did it himself")
        self.assertEqual(hq.load_state()["decisions"]["1"]["status"], "obsolete")

    def test_the_guard_is_pure(self):
        d = {"id": 7}
        self.assertIn("--owner-quote", hq.decision_close_refusal(d, "done", "  ", None))
        self.assertIsNone(hq.decision_close_refusal(d, "done", "go 7", None))
        self.assertIn("--note", hq.decision_close_refusal(d, "declined", None, ""))
        self.assertIsNone(hq.decision_close_refusal(d, "declined", None, "he said no"))


# HQ-RESULT lines of deliver=local tasks that once raised «says done but there is no new commit» (all false alarms)
LOCAL_FALSE_ALARMS = [
    ("T141", "final pass 19/20 (one flaky case) ~/.local/state/openhq/reports/T141.md",
     "~/.local/state/openhq/reports/T141.md"),
    ("T195", "checked metrics in hq.py (514 tests OK) + new skill ~/.local/state/openhq/reports/T195.md",
     "~/.local/state/openhq/reports/T195.md"),
    ("T208", "hq.py asks + HQ home card list via mirror; 558 tests OK "
             "/tmp/kit-fixture/reports/T208.md",
     "/tmp/kit-fixture/reports/T208.md"),
    ("T212", "blog.example.com analytics: bot IP filter active, backup + undo saved "
             "~/notes/2026-11-05-analytics-filter/report.md", "~/notes/2026-11-05-analytics-filter/report.md"),
    ("T260", "summary delivered once (message_id=100, key --once "
             "summary-2026-11-06), plan unchanged, no commits", None),
    ("T202", "code computes dates in prompts, 119 tests pass, sent owner update (msg 19)", None),
    ("T144", "PR https://github.com/acme/api/pull/50 merged (`c285ca5`), deployed", None),
]


class DeliverModeAwareVerifier(unittest.TestCase):
    """Most «no new commit» and «no PR» alarms on local and merge tasks were false: judge by the deliver mode."""

    def local(self, result, artifacts=None, dirty=0, created=NOW - 600_000):
        data, state, wt, _ = with_task(f"Done.\nHQ-RESULT: done — {result}", shape="ship", deliver="local",
                                       start_head="a" * 40, created=created)
        data["heads"] = {wt["path"]: "a" * 40}  # no new commit
        data["artifacts"] = artifacts or {}
        if dirty:
            data.setdefault("git", {})[wt["path"]] = "## x\n" + " M f\n" * dirty
        snap = snapshot(data, state=state)
        return [i for i in items(snap) if i["kind"].startswith("task_")]

    def test_real_local_results_with_a_delivered_artifact_are_done(self):
        for tid, result, path in LOCAL_FALSE_ALARMS:
            got = self.local(result, {path: NOW - 60_000} if path else {})
            self.assertEqual([i["kind"] for i in got], ["task_done"], tid)
            self.assertIn("no commit;", got[0]["why"], tid)

    def test_a_named_file_that_is_missing_or_older_than_the_task_is_not_evidence(self):
        result = "rules updated ~/.claude/skills/x/SKILL.md"
        self.assertEqual([i["kind"] for i in self.local(result)], ["task_unmet"])
        old = {"~/.claude/skills/x/SKILL.md": NOW - 86_400_000}
        self.assertEqual([i["kind"] for i in self.local(result, old)], ["task_unmet"])

    def test_no_evidence_or_a_dirty_tree_stays_unmet(self):
        self.assertEqual([i["kind"] for i in self.local("fixed it")], ["task_unmet"])
        got = self.local("sent (message_id=5)", dirty=2)
        self.assertEqual([i["kind"] for i in got], ["task_unmet"])

    def test_evidence_helpers(self):
        self.assertEqual(hq.result_pr_refs("merged #4434 into hotfix https://github.com/acme/web-app/pull/4434",
                                           "acme/web-app"), ["acme/web-app#4434"])
        self.assertEqual(hq.result_pr_refs("docs #12 squash-merged", "docs-org/docs"), ["docs-org/docs#12"])
        self.assertEqual(hq.result_pr_refs("docs-org/cdn#11 merged", None), ["docs-org/cdn#11"])
        self.assertEqual(hq.result_pr_refs("docs #12 merged", None), [])

    def merge_task(self, result, ref, pr_state="MERGED", base="hotfix", default="development", policy=None,
                   task_text="Merge #4434 per flow-pr-merge"):
        data, state, wt, _ = with_task(f"Merged.\nHQ-RESULT: done — {result}", shape="ship", deliver="pr",
                                       task=task_text, ended=NOW - 30 * 60_000, created=NOW - 60 * 60_000)
        data["pr"][wt["path"]] = {"none": True}  # the worktree's own branch has no PR (or sits on hotfix: no lookup)
        slug, num = ref.split("#")
        data["pr_refs"] = {ref: {"number": int(num), "state": pr_state, "baseRefName": base,
                                 "url": f"https://github.com/{slug}/pull/{num}", "headRefOid": "f" * 40,
                                 "statusCheckRollup": GREEN}}
        data["default_branches"] = {slug: default}
        state["remote_cache"] = {wt["repoId"]: {"ts": NOW, "slug": slug}}
        snap = snapshot(data, state=state, policy={"adapters": {"github": True}, **(policy or {})})
        return snap, wt

    def test_a_merge_task_is_judged_by_the_pr_its_result_names(self):
        for tid, result, ref in (
                ("T126", "merged #4434 into hotfix as 5107b62b4e, task set to Done "
                         "https://github.com/acme/web-app/pull/4434", "acme/web-app#4434"),
                ("T144", "PR https://github.com/docs-org/worker-svc/pull/50 merged (`c285ca5`), deployed",
                 "docs-org/worker-svc#50"),
                ("T158", "docs #12 squash-merged as 69821078e36d; master Lint run green", "docs-org/docs#12"),
                ("T236", "#4567 already merged into hotfix by Kim (477b8642d2, Release 4.3)",
                 "acme/web-app#4567")):
            snap, _ = self.merge_task(result, ref, default="hotfix")
            got = [i["kind"] for i in items(snap) if i["kind"].startswith("task_")]
            self.assertEqual(got, ["task_done"], tid)
            self.assertIn("merged", items(snap, "task_done")[0]["why"], tid)
        snap, _ = self.merge_task("fixed it, no PR link", "acme/web-app#4434")
        self.assertEqual([i["kind"] for i in items(snap) if i["kind"].startswith("task_")], ["task_unmet"])

    def test_a_pr_merged_off_the_default_branch_raises_landed_off_branch(self):
        # cdn#11: base release/0.1.6-base, default master; HQ told Lee the fix was in the release
        snap, _ = self.merge_task("docs-org/cdn#11 merged", "docs-org/cdn#11", base="release/0.1.6-base",
                                  default="master", task_text="fix /cdn cache headers")
        (off,) = items(snap, "landed_off_branch")
        self.assertEqual(off["priority"], 2)
        self.assertIn("release/0.1.6-base, not master", off["why"])
        self.assertEqual([i["kind"] for i in items(snap) if i["kind"].startswith("task_")], ["task_done"])

    def test_the_base_passes_when_policy_or_the_task_names_it(self):
        pol = {"repo": {None: {}}}
        snap, wt = self.merge_task("merged #4434", "acme/web-app#4434", base="hotfix", default="development",
                                   task_text="merge it")
        self.assertTrue(items(snap, "landed_off_branch"))  # hotfix is long-lived and nobody allowed it
        pol = {"repo": {wt["repo"]: {"pr_bases": ["hotfix"]}}}
        snap, _ = self.merge_task("merged #4434", "acme/web-app#4434", base="hotfix", default="development",
                                  policy=pol, task_text="merge it")
        self.assertFalse(items(snap, "landed_off_branch"))
        snap, _ = self.merge_task("merged #4434", "acme/web-app#4434", base="hotfix", default="development",
                                  task_text="Merge #4434 (branch x, base hotfix) per flow-pr-merge")
        self.assertFalse(items(snap, "landed_off_branch"))

    def test_an_open_stacked_pr_passes_an_open_pr_on_a_release_branch_does_not(self):
        t = {"id": "T9", "task": "fix it"}
        pr = {"number": 3, "state": "OPEN", "base": "feat/parent"}
        self.assertIsNone(hq.pr_base_problem(t, pr, "master"))
        self.assertIn("targets release/1.2", hq.pr_base_problem(t, {**pr, "base": "release/1.2"}, "master"))
        self.assertIsNone(hq.pr_base_problem(t, {**pr, "base": "master"}, "master"))
        self.assertIsNone(hq.pr_base_problem(t, {**pr, "base": "release/1.2"}, None))  # default unknown: no alarm

    def test_local_commits_off_the_deploy_branch_raise_landed_off_branch(self):
        # commits on worktree branch debrief-dedup while the habits bot runs from main
        for landed, want in ((False, 1), (True, 0), (None, 0)):
            data, state, wt, _ = with_task("HQ-RESULT: done — dedup fixed", shape="ship", deliver="local",
                                           start_head="a" * 40)
            wt["branch"] = "refs/heads/debrief-dedup"
            data["heads"] = {wt["path"]: "b" * 40}
            data["landed"] = {} if landed is None else {f"{'b' * 40}@main": landed}
            snap = snapshot(data, state=state, policy={"repo": {wt["repo"]: {"deploy_branch": "main"}}})
            self.assertEqual(len(items(snap, "landed_off_branch")), want, landed)
            self.assertEqual(len(items(snap, "task_done")), 1)
        self.assertIn("runs from main", hq.local_branch_problem(
            {"id": "T256", "repo": "habits", "start_head": "a"}, "b" * 40, "debrief-dedup", "main",
            SimpleNamespace(commit_landed=lambda *a: False), "/x"))




class RetroTest(TempState):
    """The weekly retro: a reminder that catches up after the Mac was off, recall's first-screen line, the questions,
    and the record (`retro done`) that ends it."""
    POL = {"owner": {"retro_day": "fri", "retro_time": "16:00", "language": "en"}}

    def at(self, y, m, d, hh=12, mm=0):
        return int(hq.dt.datetime(y, m, d, hh, mm).timestamp() * 1000)

    def test_slot_follows_owner_day_and_time_and_a_late_mac_still_gets_it(self):
        fri, mon = self.at(2026, 11, 6, 16, 0), self.at(2026, 11, 9, 9, 0)
        self.assertEqual(hq.retro_slot_ms(self.POL, mon), fri)
        sc = next(x for x in hq.build_schedules(self.POL) if x["name"] == "retro-reminder")
        self.assertEqual(sc["cron"], "0 16 * * 5")
        self.assertGreaterEqual(sc["max_late_h"], (mon - fri) / 3_600_000)  # Friday's slot still fires on Monday
        moved = {"owner": {"retro_day": "mon", "retro_time": "09:30"}}
        self.assertEqual(next(x for x in hq.build_schedules(moved) if x["name"] == "retro-reminder")["cron"],
                         "30 9 * * 1")

    def test_due_after_the_slot_until_retro_done_and_never_on_install_day(self):
        before, after = self.at(2026, 11, 6, 15, 0), self.at(2026, 11, 6, 17, 0)
        self.assertFalse(hq.retro_due({"baseline_ms": after - 60_000}, self.POL, after))  # installed after the slot
        st = {"baseline_ms": before - 86_400_000}
        self.assertFalse(hq.retro_due(st, self.POL, before))
        self.assertTrue(hq.retro_due(st, self.POL, after))
        st["retro"] = {"last_ms": after - 1000}
        self.assertFalse(hq.retro_due(st, self.POL, after))

    def test_recall_prints_retro_due_on_the_first_screen(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": 1}))
        with mock.patch.object(hq, "load_policy", return_value=self.POL), \
                mock.patch.dict(os.environ, CLAUDE_PROJECT_DIR=str(hq.HQ_HOME)):
            out = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True)))
        head = out.splitlines()[:3]
        self.assertTrue(any(l.startswith("## Retro due") and "retro" in l for l in head), head)

    def test_reminder_is_one_p2_line_with_the_hint_and_makes_no_ledger_row(self):
        st = {"baseline_ms": 1}
        with mock.patch.object(hq, "load_policy", return_value=self.POL):
            res = hq.local_retro_reminder(st, self.at(2026, 11, 6, 17))
        self.assertEqual(res["prio"], 2)
        self.assertIn("Retro due", res["actions"][0])
        self.assertIn("last retro never", res["actions"][0])
        it = _ob_item("schedule_result", "schedule_result:retro-reminder:s", workspace="retro-reminder",
                      acts=res["actions"], prio=2)
        self.assertEqual(hq.obligation_specs(it), [])
        st["retro"] = {"last_ms": self.at(2026, 11, 6, 18)}
        with mock.patch.object(hq, "load_policy", return_value=self.POL):
            self.assertEqual(hq.local_retro_reminder(st, self.at(2026, 11, 6, 19))["actions"], [])

    def test_questions_answers_done_and_the_fix_to_verify(self):
        q = io_capture(lambda: hq.cmd_retro(SimpleNamespace(op="questions", json=False)))
        self.assertEqual(len(q.splitlines()), 4)
        io_capture(lambda: hq.cmd_retro(SimpleNamespace(op="answer", q=2, text="too many pings")))
        self.assertIn("too many pings", hq.read_timeline(1)[-1]["text"])
        base = dict(id=None, until=None, repo=None, note=None, all=False, after=None, unless=None)
        due = hq.local_date()
        io_capture(lambda: hq.cmd_followup(SimpleNamespace(**base, op="add", due=due, key="retro-verify:pings",
                                                          text="check pings dropped after D3")))
        h = hq.retro_hint(hq.load_state(), hq.now_ms())
        self.assertEqual([f["key"] for f in h["retro_fixes_to_verify"]], ["retro-verify:pings"])
        out = json.loads(io_capture(lambda: hq.cmd_retro(SimpleNamespace(op="done", report="/r/retro.md"))))
        self.assertTrue(out["ok"])
        st = hq.load_state()
        self.assertEqual(st["retro"]["report"], "/r/retro.md")
        self.assertEqual(hq.read_timeline(1)[-1]["kind"], "retro")


class RetroHintCorrections(TempState):
    def test_status_lists_the_corrections_since_the_last_retro(self):
        hq.timeline("old correction", None, "correction", ts_ms=hq.now_ms() - 3 * 86_400_000)
        with hq.locked_state() as st:
            st["retro"] = {"last_ms": hq.now_ms() - 2 * 86_400_000}
        hq.timeline("don't ping Sam before 10", None, "correction")
        h = hq.retro_hint(hq.load_state(), hq.now_ms())
        self.assertEqual(h["corrections"], 1)
        self.assertTrue(h["correction_texts"][0].endswith("don't ping Sam before 10"))


class Language(TempState):
    def test_unknown_language_defaults_to_the_waiting_block(self):
        with mock.patch.dict(os.environ, {"OPENHQ_LANG": ""}), \
                mock.patch.object(hq, "load_policy", return_value={"owner": {"language": "xx"}}):
            self.assertEqual(hq.T("none"), "Nothing is waiting for you.")
        with mock.patch.dict(os.environ, {"OPENHQ_LANG": ""}), mock.patch.object(hq, "load_policy", return_value={}):
            self.assertEqual(hq.T("none"), "Nothing is waiting for you.")
        with mock.patch.dict(os.environ, {"OPENHQ_LANG": "xx"}):
            self.assertEqual(hq.T("head"), "Waiting for you")  # unknown language: English
        self.assertEqual(set(hq.STRINGS), {"en"})


class FailClosedPolicy(TempState):
    """Review 1 findings 2, 5, 11 and review 2 N2: a missing or broken policy never widens what HQ may do,
    and never stops the watcher."""

    def load(self, text):
        f = self.tmp / "policy.toml"
        if text is None:
            f.unlink(missing_ok=True)
        else:
            f.write_text(text)
        with mock.patch.object(hq, "POLICY_FILE", f):
            return hq.load_policy(), hq.policy_problem()

    def test_a_missing_file_means_brief_and_no_auto_cleanup(self):
        pol, prob = self.load(None)
        self.assertIn("missing", prob)
        self.assertEqual(hq.policy_for("any", pol)["autonomy"], "brief")
        self.assertFalse(hq.auto_conf(pol)["enabled"])

    def test_string_booleans_and_bad_values_are_errors_and_the_last_good_policy_stays(self):
        good, prob = self.load('[default]\nautonomy = "approve"\n')
        self.assertIsNone(prob)
        for bad in ('[default]\nagent_bypass = "false"\n', '[repo.x]\nmerge_own = "no"\n',
                    '[owner]\nretro_time = "24:00"\n', '[schedules.pulse]\ncron = "61 * * * *"\n',
                    '[default]\nautonomy = "yolo"\n', '[default]\nescalate = ["("]\n', '[adapters]\ngithub = "yes"\n',
                    '[default\nautonomy = "full"\n'):
            pol, prob = self.load(bad)
            self.assertIsNotNone(prob, bad)
            self.assertEqual(pol, good, bad)  # the last valid policy, never the broken one
        self.assertFalse(hq.policy_for("x", {"repo": {"x": {"merge_own": "no"}}})["merge_own"])  # never truthy

    def test_a_dotted_repo_name_must_be_quoted(self):
        self.assertTrue(hq.policy_problems({"repo": {"next": {"js": {"autonomy": "brief"}}}}))
        self.assertEqual(hq.policy_problems({"repo": {"next.js": {"autonomy": "brief"}}}), [])

    def test_the_snapshot_raises_it_and_recall_prints_it_first(self):
        f = self.tmp / "policy.toml"
        f.write_text('[owner]\nretro_time = "24:00"\n')
        with mock.patch.object(hq, "POLICY_FILE", f):
            snap = snapshot(policy=None)
            out = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True)))
        got = [i for i in snap["attention"] if i["worktree_id"] == "source:policy"]
        self.assertEqual([(i["kind"], i["priority"]) for i in got], [("source_blind", 1)])
        self.assertIn("POLICY PROBLEM", out.splitlines()[1])

    def test_any_poll_error_keeps_the_watcher_alive(self):
        with mock.patch.object(hq, "collect", side_effect=ValueError("boom")):
            kind, _ = hq.watch_loop(0, 0, 2, notify_user=False, src=Fixture(FIXTURE), sleep=lambda s: None)
        self.assertEqual(kind, "timeout")
        self.assertEqual(hq.load_state()["sources"]["hq"]["fails"], 1)


class Hardening(TempState):
    def test_control_bytes_never_reach_a_pane(self):
        self.assertEqual(hq.strip_controls("ok\x15\x1b[2Kgo\x7f\x9b\tx\ny"), "ok[2Kgo\tx\ny")
        self.assertEqual(hq.clip("a\x15b\x1bc", 10), "abc")
        args = send_args(terminal="term_x", text="fix it\x15 now", enter=True, reason="r")
        with mock.patch.object(hq, "locate", return_value=(None, None, None)):
            hq.do_send(args)
        self.assertEqual(args.text, "fix it now")

    def test_start_takes_only_known_agent_names(self):
        for bad in ("sh -c 'x'", "codex --dangerously-bypass-approvals-and-sandbox", "Claude", "../x"):
            self.assertFalse(hq.AGENT_NAME_RE.fullmatch(bad) and bad in hq.KNOWN_AGENTS, bad)

    def test_github_is_off_unless_the_policy_turns_it_on(self):
        self.assertFalse(hq.adapter_on("github", {}))
        self.assertTrue(hq.adapter_on("github", {"adapters": {"github": True}}))
        self.assertNotIn("github-sweep", [s["name"] for s in hq.build_schedules({})])
        calls = []

        class Counting(Fixture):
            def inbox(self, *a, **k):
                calls.append("inbox")
                return super().inbox(*a, **k)

            def pr(self, *a, **k):
                calls.append("pr")
                return super().pr(*a, **k)
        snapshot(policy={"default": {"autonomy": "full"}})
        hq.collect(Counting(FIXTURE), state={}, policy={})
        self.assertEqual(calls, [])

    def test_no_retro_due_on_install_day(self):
        pol = {"owner": {"retro_day": "fri", "retro_time": "16:00"}}
        fri_17 = local_ms(2026, 11, 6, 17, 0)
        st = {"baseline_ms": fri_17 - 30 * 60_000 - hq.FIRST_RUN_BASELINE_H * 3_600_000,
              "first_seen_ms": fri_17 - 30 * 60_000}  # installed at 16:30, after the slot
        self.assertFalse(hq.retro_due(st, pol, fri_17))
        self.assertTrue(hq.retro_due(st, pol, fri_17 + 7 * 86_400_000))

    def test_auto_cleanup_never_removes_siblings_or_idle_pushed_work_on_its_own(self):
        self.assertEqual(set(hq.AUTO_CLEANUP_TIERS), {"merged_clean", "review_done", "hq_throwaway"})

    def test_a_corrupt_state_stops_hq_and_is_never_overwritten(self):
        with hq.locked_state() as st:
            st["decision_seq"] = 3
        with hq.locked_state() as st:
            st["x"] = 1
        self.assertTrue((self.tmp / "state.json.bak").exists())
        hq.STATE_FILE.write_text('{"decision_seq": 3, "x"')  # truncated
        with self.assertRaises(hq.StateCorrupt):
            with hq.locked_state():
                pass
        self.assertEqual(hq.STATE_FILE.read_text(), '{"decision_seq": 3, "x"')  # untouched
        self.assertEqual(json.loads((self.tmp / "state.json.bak").read_text())["decision_seq"], 3)

    def test_recall_in_a_worker_checkout_of_the_home_is_not_hq(self):
        with mock.patch.dict(os.environ, CLAUDE_PROJECT_DIR=str(self.tmp)):
            out = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=3, no_deja=True)))
        self.assertIn("not OpenHQ", out)
        self.assertNotIn("Retro due", out)

    def test_corrections_need_the_cue_up_front(self):
        self.assertFalse(any(r.search("go 3, but don't merge yet") for n, r in hq.CORRECTION_CUE_RES if n == "don't"))
        self.assertTrue(any(r.search("don't do that again") for n, r in hq.CORRECTION_CUE_RES if n == "don't"))
        self.assertEqual(hq.hold_refs("see #35 and #1200"), {"#35", "#1200"})


# ---------------------------------------------------------------- v0.1.2: gaps from the review

class ResourceGate(unittest.TestCase):
    def test_conf_merges_defaults_and_turns_off(self):
        self.assertEqual(hq.resource_conf({})["min_free_gb"], 15)
        self.assertEqual(hq.resource_conf({"resources": {"min_free_gb": 5}})["min_free_gb"], 5)
        self.assertFalse(hq.resource_conf({"resources": {"enabled": False}})["enabled"])

    def test_low_disk_refuses_even_with_force_and_load_only_without(self):
        c = hq.resource_conf({})
        self.assertIn("GB free", hq.resource_refusal({"free_gb": 9.0, "load1": 1, "cores": 8}, c, force=True))
        busy = {"free_gb": 100.0, "load1": 40.0, "cores": 8}
        self.assertIn("load average", hq.resource_refusal(busy, c))
        self.assertIsNone(hq.resource_refusal(busy, c, force=True))
        self.assertIn("memory pressure", hq.resource_refusal({"free_gb": 100.0, "mem": "critical"}, c))
        self.assertIsNone(hq.resource_refusal({"free_gb": None, "load1": None}, c))  # unreadable never refuses
        self.assertIsNone(hq.resource_refusal(None, c))
        self.assertIsNone(hq.resource_refusal({"free_gb": 1.0}, hq.resource_conf({"resources": {"enabled": False}})))

    def test_disk_item_levels_and_the_header_line(self):
        c = hq.resource_conf({})
        self.assertEqual(hq.disk_item(10, c)[0], 1)
        self.assertEqual(hq.disk_item(30, c)[0], 2)
        self.assertIsNone(hq.disk_item(80, c))
        self.assertEqual(hq.resources_line({"free_gb": 52.4, "load1": 2.1, "cores": 10, "mem": "normal"}),
                         "resources: 52 GB free · load 2.1 on 10 cores · memory normal")

    def test_collect_makes_a_disk_low_item_from_the_reading(self):
        snap = snapshot({**FIXTURE, "resources": {"free_gb": 8.0, "load1": 1.0, "cores": 8, "mem": "normal"}})
        low = items(snap, "disk_low")
        self.assertEqual(len(low), 1)
        self.assertEqual(low[0]["priority"], 1)
        self.assertEqual(snap["resources"]["free_gb"], 8.0)
        self.assertFalse(items(snapshot(FIXTURE), "disk_low"))  # no reading: no item


class StartResourcesAndAdvisor(StartBase):
    def test_start_refuses_on_a_full_disk(self):
        low = {**FIXTURE, "resources": {"free_gb": 3.0, "load1": 0.5, "cores": 8, "mem": "normal"}}
        args = SimpleNamespace(worktree_id=self.wt["worktreeId"], repo_id=None, name=None, shape="scout", deliver=None,
                               title="t", task="x", done="report", agent="claude", user_asked=True, for_kind=None,
                               decision=None, from_scout=None, force_resources=True)
        out = io.StringIO()
        with mock.patch.object(hq, "DRY_RUN", True), mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture(low)), mock.patch("sys.stdout", out):
            with self.assertRaises(SystemExit):
                hq.cmd_start(args)
        self.assertIn("GB free", out.getvalue())

    def test_advisor_model_as_worker_needs_the_owners_words(self):
        pol = {"advisor": {"enabled": True}}
        with mock.patch.object(hq, "advisor_model", return_value="claude-fable-5-1"):
            self.assertIn("advisor model", hq.advisor_worker_refusal("claude-fable-5-1", None, pol))
            self.assertIsNone(hq.advisor_worker_refusal("claude-fable-5-1", "run this one on fable", pol))
            self.assertIsNone(hq.advisor_worker_refusal("sonnet", None, pol))
            self.assertIsNone(hq.advisor_worker_refusal("claude-fable-5-1", None, {"advisor": {"enabled": True,
                                                                                               "never_as_worker": False}}))
            self.assertIsNone(hq.advisor_worker_refusal("claude-fable-5-1", None, {}))


class RepropposeCheck(unittest.TestCase):
    def test_an_old_similar_decision_and_its_done_task_are_named(self):
        day = 86_400_000
        st = {"decisions": {"D1": {"id": "D1", "status": "open", "opened_ms": NOW - 5 * day,
                                   "summary": "nightly backup of HQ state to the private mirror repo", "proposal": ""},
                            "D2": {"id": "D2", "status": "open", "opened_ms": NOW - day,
                                   "summary": "nightly backup of HQ state to the private mirror repo", "proposal": ""},
                            "D3": {"id": "D3", "status": "closed", "opened_ms": NOW - 9 * day,
                                   "summary": "rename the retro report template", "proposal": ""}},
              "tasks": {"T1": {"id": "T1", "decision": "D1", "status": "done", "result": "HQ-RESULT: done — mirror runs"}}}
        out = hq.similar_decisions(st, "nightly backup of the HQ state to a private mirror repo", NOW)
        self.assertEqual(len(out), 1)  # D2 is too recent, D3 is unrelated
        self.assertIn("D1", out[0])
        self.assertIn("task T1 carried it out", out[0])
        self.assertEqual(hq.similar_decisions(st, "ok go", NOW), [])


class BriefRulesV012(unittest.TestCase):
    def brief(self, policy, shape="ship"):
        t = {"id": "T9", "title": "fix", "task": "do", "done": "tests pass", "shape": shape, "deliver": "local",
             "repo": "web"}
        with mock.patch.object(hq, "load_policy", return_value=policy):
            return hq.task_brief(t)

    def test_credentials_rule_and_full_paths_in_every_brief(self):
        b = self.brief({})
        self.assertIn(hq.CREDENTIAL_RULE, b)
        self.assertIn("give its full path on a line of its own", b)
        self.assertNotIn(hq.QA_RULES["browser"], b)

    def test_a_ui_repo_gets_the_browser_qa_rule_on_ship_tasks_only(self):
        pol = {"repo": {"web": {"qa": "browser"}}}
        self.assertIn(hq.QA_RULES["browser"], self.brief(pol))
        self.assertNotIn(hq.QA_RULES["browser"], self.brief(pol, shape="scout"))


class PolicyKeysV012(unittest.TestCase):
    def test_new_keys_are_checked(self):
        self.assertTrue(hq.policy_problems({"resources": {"min_free_gb": "lots"}}))
        self.assertTrue(hq.policy_problems({"repo": {"web": {"qa": "manual"}}}))
        self.assertTrue(hq.policy_problems({"advisor": {"never_as_worker": "yes"}}))
        self.assertTrue(hq.policy_problems({"schedules": {"github-sweep": {"model": 3}}}))
        self.assertTrue(hq.policy_problems({"owner": {"docs_dir": 1}}))
        self.assertEqual(hq.policy_problems({"resources": {"min_free_gb": 10, "warn_free_gb": 30},
                                             "repo": {"web": {"qa": "browser"}},
                                             "advisor": {"enabled": True, "never_as_worker": True},
                                             "schedules": {"github-sweep": {"model": "sonnet"}},
                                             "owner": {"docs_dir": "~/Documents/HQ"}}), [])

    def test_the_template_policy_is_clean(self):
        if TEMPLATE_POLICY.exists():
            import tomllib
            self.assertEqual(hq.policy_problems(tomllib.loads(TEMPLATE_POLICY.read_text())), [])

    def test_a_headless_schedule_takes_its_model_override(self):
        sched = {s["name"]: s for s in hq.build_schedules({"adapters": {"github": True},
                                                           "schedules": {"github-sweep": {"model": "sonnet"}}})}
        self.assertEqual(sched["github-sweep"].get("model"), "sonnet")
        self.assertIn("monitor", sched)


class MonitorChecksV012(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp())

    def plist(self, label, **kw):
        import plistlib
        with (self.tmp / f"{label}.plist").open("wb") as f:
            plistlib.dump({"Label": label, "ProgramArguments": ["/bin/true"], **kw}, f)

    def test_launchd_names_a_user_agent_that_is_not_loaded(self):
        self.plist("dev.backup")
        self.plist("dev.loaded")
        self.plist("dev.off", Disabled=True)
        self.plist("com.vendor.updater")  # not the user's prefix
        with mock.patch.object(hq, "LAUNCH_AGENTS_DIR", self.tmp), \
                mock.patch.object(hq, "launchctl_list", return_value={"dev.loaded": {"pid": 1, "status": "0"}}), \
                mock.patch.object(hq, "launchctl_disabled", return_value=set()):
            found, upd = hq.check_launchd(mon_ctx())
        self.assertEqual([f["key"] for f in found], ["launchd:dev.backup"])
        self.assertEqual(upd["agents"], 3)

    def test_keepalive_without_a_pid_is_an_action(self):
        self.plist("dev.db", KeepAlive=True)
        with mock.patch.object(hq, "LAUNCH_AGENTS_DIR", self.tmp), \
                mock.patch.object(hq, "launchctl_list", return_value={"dev.db": {"pid": None, "status": "1"}}), \
                mock.patch.object(hq, "launchctl_disabled", return_value=set()):
            found, _ = hq.check_keepalive(mon_ctx())
        self.assertIn("kickstart", found[0]["text"])

    def test_job_logs_quote_a_fresh_warning(self):
        log = self.tmp / "job.log"
        log.write_text("start\nWARN destination not mounted\ndone\n")
        self.plist("dev.job", StandardOutPath=str(log))
        with mock.patch.object(hq, "LAUNCH_AGENTS_DIR", self.tmp):
            found, _ = hq.check_job_logs(mon_ctx(now=int(time.time() * 1000)))
        self.assertEqual(len(found), 1)
        self.assertIn("destination not mounted", found[0]["text"])

    def test_usage_is_a_fact_from_the_file(self):
        f = self.tmp / "usage.json"
        f.write_text(json.dumps({"rate_limits": {"seven_day": {"used_percentage": 63.4}}}))
        pol = {"monitor": {"usage_file": str(f)}}
        ctx = {**mon_ctx(conf=hq.monitor_conf(pol), now=int(time.time() * 1000)), "policy": pol}
        found, upd = hq.check_usage(ctx)
        self.assertEqual(upd["pct"], 63.4)
        self.assertIn("never a reason to pause", found[0]["text"])
        with mock.patch.object(hq, "load_policy", return_value=pol):
            self.assertEqual(hq.usage_line(pol), "usage: week 63%")

    def test_checks_without_their_config_are_silent(self):
        ctx = {**mon_ctx(), "policy": {}}
        for fn in (hq.check_expiry, hq.check_usage, hq.check_dependabot, hq.check_actions_spend, hq.check_ghas):
            self.assertEqual(fn(ctx)[0], [], fn.__name__)
        on = {"adapters": {"github": True}}  # the adapter alone: the org checks still need [monitor] github_org
        ctx = {**mon_ctx(conf=hq.monitor_conf(on)), "policy": on}
        self.assertEqual(hq.check_actions_spend(ctx)[0], [])
        self.assertEqual(hq.check_ghas(ctx)[0], [])

    def test_the_daily_run_lists_only_known_checks(self):
        self.assertTrue(set(hq.MONITOR_DAILY) <= set(hq.MONITOR_FUNCS))


class MonitorGitHubV012(unittest.TestCase):
    POL = {"adapters": {"github": True}, "monitor": {"github_org": GH_ORG}}

    def ctx(self):
        return {**mon_ctx(conf=hq.monitor_conf(self.POL)), "policy": self.POL}

    def run_check(self, fn, **kw):
        fake = FakeRun(gh_rules(ORG_REPOS, MY_REPOS, **kw))
        with mock.patch.object(hq, "run", fake):
            return fn(self.ctx())

    def test_dependabot_asks_for_off_repos_and_counts_hot_alerts(self):
        found, upd = self.run_check(hq.check_dependabot, alerts_on={"docs-org/mobile-app", "me/scribe"},
                                    severities={"docs-org/mobile-app": ["critical", "low", "high"]})
        self.assertEqual(upd["coverage"], {"docs-org/mobile-app": "on", "docs-org/worker": "off",
                                           "me/ai-digest": "off", "me/scribe": "on"})
        texts = " | ".join(f["text"] for f in found)
        self.assertIn("ASK the user to enable Dependabot alerts on me/ai-digest", texts)
        self.assertIn("open critical/high: mobile-app 2", texts)
        self.assertNotIn("docs-org/rss", texts)  # not pushed in 90 days
        self.assertNotIn("me/fork", texts)

    def test_actions_spend_over_the_budget_is_an_action(self):
        summ = {"timePeriod": {"year": 2026, "month": 11},
                "usageItems": [{"product": "actions", "netAmount": 9.0}, {"product": "packages", "netAmount": 50}]}
        found, upd = self.run_check(hq.check_actions_spend, summary=summ,
                                    budgets=[{"budget_product_sku": "actions", "budget_amount": 10,
                                              "prevent_further_usage": True}])
        self.assertEqual((upd["net"], upd["cap"], upd["pct"]), (9.0, 10.0, 90.0))
        self.assertEqual([f["key"] for f in found if f["level"] == "action"], ["actions_spend:2026-11:80"])

    def test_ghas_turned_on_is_an_action(self):
        found, upd = self.run_check(hq.check_ghas, org={"advanced_security_enabled_for_new_repositories": True},
                                    sa={"docs-org/worker": {"secret_protection": {"status": "enabled"},
                                                             "secret_scanning": {"status": "enabled"}}})
        keys = {f["key"] for f in found}
        self.assertIn("ghas:org:new_repos", keys)
        self.assertIn("ghas:docs-org/worker:secret_protection", keys)
        self.assertNotIn("ghas:docs-org/worker:secret_scanning", keys)  # free on its own: not a billed feature
        self.assertEqual(upd["private_repos"], 3)

    def test_expiry_soon_is_an_action_and_a_renewal_an_insight(self):
        import datetime as dt
        now = dt.datetime.fromtimestamp(NOW / 1000, dt.timezone.utc)
        pol = {"monitor": {"hosts": ["a.example", "b.example"], "domains": ["example.org"]}}
        ctx = {**mon_ctx(conf=hq.monitor_conf(pol), prev={"certs": {"b.example": "2020-01-01"}}), "policy": pol}
        ends = {"a.example": now + dt.timedelta(days=5), "b.example": now + dt.timedelta(days=80)}
        with mock.patch.object(hq, "cert_end", lambda h: ends[h]), \
                mock.patch.object(hq, "domain_end", lambda d: (now + dt.timedelta(days=10)).date()):
            found, _ = hq.check_expiry(ctx)
        lv = {f["key"].split(":")[0] + ":" + f["key"].split(":")[1]: f["level"] for f in found}
        self.assertEqual(lv, {"cert:a.example": "action", "cert:b.example": "insight", "domain:example.org": "action"})


class TaskNextState(TempState):
    """A scout verdict or a partial ship result closed with no next state is lost: closing it as done needs --next,
    every brief asks for NEXT: lines, recall lists scouts with no next step."""

    def _state(self, **tasks):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"tasks": tasks, "decisions": {"40": {"id": 40, "summary": "x"}},
                                             "followups": {"12": {"id": 12, "text": "check"}}}))

    def close(self, tid, nxt=None, op="close"):
        args = SimpleNamespace(op=op, id=tid, outcome="done", note="read", next=nxt)
        with mock.patch("builtins.print"):
            hq.cmd_task(args)
        return hq.load_state()["tasks"][tid]

    def test_a_scout_closes_only_with_a_next_state_that_exists(self):
        self._state(T5={"id": "T5", "shape": "scout", "status": "reported", "next_rule": True,
                        "result": "HQ-RESULT: done — verdict: adopt option 2"})
        with self.assertRaises(SystemExit) as e:
            self.close("T5")
        self.assertIn("--next decision:N", str(e.exception.code))
        for bad in ("decision:999", "task:T77", "task:T5", "followup:F99", "none:", 'none:"short"', "maybe"):
            with self.assertRaises(SystemExit):
                self.close("T5", bad)
        self.assertEqual(hq.load_state()["tasks"]["T5"]["status"], "reported")
        t = self.close("T5", "decision:40")
        self.assertEqual((t["status"], t["next"]), ("done", "decision:40"))

    def test_partial_ship_results_need_it_and_whole_ones_and_old_tasks_do_not(self):
        base = {"shape": "ship", "status": "running", "next_rule": True}
        cases = {"T1": "HQ-RESULT: done — 2 of 4 steps", "T2": "HQ-RESULT: blocked — needs an approval",
                 "T3": "HQ-RESULT: done — merged, 4 of 4 checks green", "T4": "HQ-RESULT: done — partial: no docs"}
        self._state(**{k: dict(base, id=k, result=v) for k, v in cases.items()},
                    T6=dict(base, id="T6", result="x", verdict={"kind": "task_unmet"}),
                    T7={"id": "T7", "shape": "scout", "status": "running"})  # started before the rule
        st = hq.load_state()
        self.assertEqual({k for k, t in st["tasks"].items() if hq.task_needs_next(t)}, {"T1", "T2", "T4", "T6"})
        self.assertIn("--next", hq.task_close_cmd(st["tasks"]["T1"]))
        self.assertNotIn("--next", hq.task_close_cmd(st["tasks"]["T3"]))
        self.assertEqual(self.close("T3")["status"], "done")
        self.assertEqual(self.close("T7")["status"], "done")  # grandfathered
        self.assertEqual(self.close("T1", 'none:"the other 2 steps were dropped"')["status"], "done")
        args = SimpleNamespace(op="close", id="T2", outcome="abandoned", note="dropped", next=None)
        with mock.patch("builtins.print"):
            hq.cmd_task(args)  # abandoned needs no next state
        self.assertEqual(hq.load_state()["tasks"]["T2"]["status"], "abandoned")

    def test_recall_lists_scouts_with_no_next_step_until_one_is_given(self):
        now = hq.now_ms()
        scout = {"shape": "scout", "status": "done", "closed_ms": now, "result": "HQ-RESULT: done — r"}
        self._state(T5=dict(scout, id="T5", title="Stack scout"), T6=dict(scout, id="T6", title="Linked"),
                    T8={"id": "T8", "shape": "ship", "status": "running", "promoted_from": "T6"})
        rec = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=5, no_deja=True)))
        self.assertIn("## Scout results with no next step (1", rec)
        self.assertIn("T5 Stack scout", rec)
        st = hq.load_state()  # a later task whose own brief names it carries it on
        st["tasks"]["T9"] = {"id": "T9", "shape": "ship", "status": "running", "task": "Do item 1 of T5's report."}
        self.assertTrue(hq.task_linked(st, st["tasks"]["T5"]))
        self.close("T5", "followup:F12", op="update")
        rec = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=5, no_deja=True)))
        self.assertNotIn("Scout results with no next step", rec)

    def test_every_brief_asks_for_next_lines_and_new_tasks_carry_the_rule(self):
        t = {"id": "T1", "title": "x", "task": "y", "done": "z", "shape": "scout", "repo": "web", "deliver": "none"}
        with mock.patch.object(hq, "load_policy", return_value={}):
            self.assertIn("at most 5 lines `NEXT:", hq.task_brief(t))
        self.assertIn('"next_rule": True', inspect.getsource(hq.cmd_start))


class CleanupRunBase(TempState):
    """A temp WORKSPACES_ROOT, an armed auto-cleanup and a recording `run` for auto-cleanup runs that act."""
    ON = {"auto_cleanup": {"enabled": True}}

    def setUp(self):
        super().setUp()
        hq._clock["now"] = NOW
        self.root = self.tmp / "ws"
        self.root.mkdir()
        self.sleeps = []
        self.patches2 = [mock.patch.object(hq, "WORKSPACES_ROOT", self.root),
                         mock.patch.object(hq, "_cleanup_sleep", self.sleeps.append)]
        for p in self.patches2:
            p.start()
        self.data = {"now_ms": NOW, "worktrees": [], "terminals": [], "screens": {}, "git": {}, "cleanup": {},
                     "sizes": {}}
        self.spawned = []
        self.state({"tasks": {}, "auto_cleanup": {"armed_ms": 0}})

    def tearDown(self):
        for p in self.patches2:
            p.stop()
        hq._clock["now"] = None
        super().tearDown()

    def state(self, st=None):
        if st is not None:
            hq.STATE_FILE.write_text(json.dumps(st))
        return json.loads(hq.STATE_FILE.read_text())

    def wt(self, name, repo="web-app", size=0.05, last=None):
        path = str(self.root / repo / name)
        self.data["worktrees"].append({"worktreeId": f"r::{path}", "displayName": name, "repo": repo, "path": path,
                                       "branch": f"refs/heads/{name}", "agents": [],
                                       "lastActivityAt": last or NOW - 10 * H, "isMainWorktree": False,
                                       "isPinned": False})
        self.data["cleanup"][path] = CleanupTest.facts(None)
        if size is not None:
            self.data["sizes"][path] = size
        return path

    def run_auto(self, policy=None, run=None, plan_only=False):
        calls = []

        def fake_run(cmd, timeout=30, cwd=None, input=None):
            calls.append((cmd, timeout))
            out = run(cmd) if run else (0, "", "")
            path = cmd[cmd.index("--worktree") + 1].removeprefix("path:") if cmd[1:3] == ["worktree", "rm"] else None
            if path and out[0] == 0:  # Orca forgets it; the folder goes too unless a test keeps it
                self.data["worktrees"] = [w for w in self.data["worktrees"] if w["path"] != path]
                if not getattr(self, "keep_dirs", False) and Path(path).is_dir():
                    hq.shutil.rmtree(path)
            return out
        with mock.patch.object(hq, "DRY_RUN", False), mock.patch.object(hq, "run", side_effect=fake_run):
            res = hq.auto_cleanup(AutoFixture(self.data), policy or self.ON, plan_only=plan_only)
        res["calls"] = calls
        return res

    def removed(self, res):
        return [r["workspace"] for r in res["removed"]]


class CleanupThroughput(CleanupRunBase):
    """Auto-cleanup removes within a size budget per run (smallest first, one deletion at a time, each re-checked
    right before its rm), a timeout is not a failure when the worktree is gone, and every run is detached: the
    watcher and the snapshot/ack catch-up spawn `hq.py auto-cleanup`, never run it in their own process."""

    def test_size_budget_removes_a_small_backlog_in_one_run_smallest_first(self):
        for i in range(11):
            self.wt(f"small{i:02}", size=0.05)
        self.wt("mid", size=3.0)
        self.wt("big", size=5.0)
        res = self.run_auto()
        self.assertEqual(len(res["removed"]), 10)  # default max_removes 10
        self.assertTrue(all(w.startswith("small") for w in self.removed(res)))
        self.assertEqual(self.state()["auto_cleanup"]["backlog"]["count"], 3)
        res = self.run_auto({"auto_cleanup": {"enabled": True, "max_removes": 50}})
        self.assertEqual(self.removed(res), ["small10", "mid"])  # 0.05 + 3 fits 6 GB; +5 GB does not
        self.assertEqual(self.state()["auto_cleanup"]["backlog"], {"ms": NOW, "count": 1, "gb": 5.0, "unknown": 0})
        self.assertEqual(self.sleeps, [30.0])  # under 1 GB no pause; 10 s per GB after the 3 GB tree (also the last)
        rm = [t for c, t in res["calls"] if c[1:3] == ["worktree", "rm"]]
        self.assertEqual(rm, [121, 210])  # rm timeout scales with size

    def test_plan_only_shows_the_budget_and_changes_nothing(self):
        for i in range(3):
            self.wt(f"small{i}", size=0.01)
        res = self.run_auto(plan_only=True)
        self.assertEqual([c["workspace"] for c in res["would_remove"]], ["small0", "small1", "small2"])
        self.assertEqual((res["removed"], res["calls"]), ([], []))
        self.assertEqual(res["backlog"]["count"], 3)
        self.assertNotIn("backlog", self.state()["auto_cleanup"])

    def test_a_tree_bigger_than_the_budget_goes_alone_and_unknown_size_counts_as_big(self):
        self.wt("huge", size=16.0)
        self.wt("unknown", size=None)
        res = self.run_auto()
        self.assertEqual(self.removed(res), ["huge"])
        self.assertEqual([t for c, t in res["calls"] if c[1:3] == ["worktree", "rm"]], [600])
        self.assertEqual(self.removed(self.run_auto()), ["unknown"])
        self.wt("tiny", size=0.01)
        self.wt("unknown2", size=None)
        self.assertEqual(self.removed(self.run_auto()), ["tiny"])  # known sizes before unknown ones

    def test_the_next_removal_waits_until_the_folder_is_gone(self):
        self.keep_dirs = True
        for n in ("a", "b"):
            Path(self.wt(n, size=0.01)).mkdir(parents=True)  # Orca deletes asynchronously: the folder stays
        t = iter(range(0, 10_000, 5))
        with mock.patch.object(hq, "_cleanup_clock", lambda: next(t)):
            res = self.run_auto()
        self.assertEqual(self.removed(res), ["a"])
        self.assertTrue(any("still being deleted: 1 workspace(s) wait" in x for x in res["lines"]))
        self.sleeps.clear()
        self.assertTrue(hq.wait_deleted(str(self.tmp / "gone"), 3.0))
        self.assertTrue(hq.wait_deleted(str(self.tmp / "gone"), None))
        self.assertEqual(self.sleeps, [30.0, 100.0])  # 10 s per GB after it vanished; unknown = 10 GB

    def test_the_run_stops_above_max_load_and_rechecks_each_candidate(self):
        self.wt("a", size=0.01)
        self.wt("b", size=0.02)
        self.data["load1"] = 45
        res = self.run_auto()
        self.assertEqual(res["removed"], [])
        self.assertTrue(any("load 45 > 30" in x for x in res["lines"]))
        self.data["load1"] = 3
        orig = hq.cleanup_plan

        def plan(src, state, policy, only=None, **kw):  # an agent started in b after the plan
            if only and hq.cleanup_cid(str(self.root / "web-app" / "b")) in only:
                next(w for w in self.data["worktrees"] if w["displayName"] == "b")["agents"] = [
                    {"state": "working", "paneKey": "p"}]
            return orig(src, state, policy, only, **kw)
        with mock.patch.object(hq, "cleanup_plan", side_effect=plan):
            res = self.run_auto()
        self.assertEqual(self.removed(res), ["a"])
        self.assertTrue(any("skipped b: it changed since the plan" in x for x in res["lines"]))

    def test_rm_timeout_is_not_a_failure_when_the_worktree_is_gone(self):
        self.wt("slow", size=4.0)
        timeout = lambda cmd: (124, "", "timeout after 240s: orca worktree rm") if cmd[1:3] == ["worktree", "rm"] \
            else (0, "", "")
        self.data["gone"] = lambda p: False
        res = self.run_auto(run=timeout)
        self.assertEqual((res["removed"], res["failed"][0]["failed_at"]), ([], f"{hq.ORCA} worktree rm --worktree"))
        self.data["gone"] = lambda p: True
        res = self.run_auto(run=timeout)
        self.assertEqual(self.removed(res), ["slow"])
        self.assertIn("but the worktree is gone", res["lines"][0])

    def test_a_failed_rm_stops_the_run(self):
        self.wt("a", size=0.01)
        self.wt("b", size=0.02)
        fail_a = lambda cmd: (1, "", "busy") if cmd[1:3] == ["worktree", "rm"] and cmd[4].endswith("/a") \
            else (0, "", "")
        res = self.run_auto(run=fail_a)
        self.assertEqual((res["removed"], len(res["failed"])), ([], 1))
        self.assertIn("1 workspace(s) wait for the next run", res["lines"])

    def test_busy_hq_catch_up_spawns_one_detached_run(self):
        st = self.state()
        st["auto_cleanup"] = {"armed_ms": 0, "last_ms": NOW - 3 * H}
        self.state(st)
        with mock.patch.object(hq, "DRY_RUN", False):
            self.assertTrue(_REAL_CATCHUP(policy=self.ON))
            self.assertFalse(_REAL_CATCHUP(policy=self.ON))  # spawned just now: no second one
        self.assertEqual(len(self.spawned), 1)
        self.assertEqual(self.spawned[0][2:], ["auto-cleanup"])
        for last, spawn, policy in ((NOW - H, 0, self.ON), (NOW - 3 * H, 0, {}),
                                    (NOW - 3 * H, NOW - 30 * 60_000, self.ON)):
            st["auto_cleanup"] = {"last_ms": last, "spawn_ms": spawn}
            self.state(st)
            with mock.patch.object(hq, "DRY_RUN", False):
                self.assertFalse(_REAL_CATCHUP(policy=policy), (last, spawn, policy))
        self.assertEqual(len(self.spawned), 1)

    def test_the_watcher_spawns_the_run_and_never_runs_it_in_its_poll(self):
        st = self.state()
        st["auto_cleanup"] = {"armed_ms": 0, "last_ms": 0}
        self.state(st)
        with mock.patch.object(hq, "DRY_RUN", False), mock.patch.object(hq, "load_policy", return_value=self.ON), \
                mock.patch.object(hq, "auto_cleanup", side_effect=AssertionError("ran in the poll")):
            hq.watch_loop(0, 0, 2, notify_user=False, src=Fixture(FIXTURE), sleep=lambda s: None, auto_clean=True)
        self.assertEqual([c[2:] for c in self.spawned], [["auto-cleanup"]])
        self.assertNotIn("busy", (self.state().get("watch") or {}).get("watcher") or {})

    def test_two_runs_never_overlap_and_manual_apply_waits_for_a_run(self):
        self.wt("a")
        import fcntl
        with open(self.tmp / "auto_cleanup.lock", "a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("in progress", self.run_auto()["skipped"])
            with mock.patch.object(hq, "load_policy", return_value={}), self.assertRaises(SystemExit) as e:
                hq.cmd_cleanup(SimpleNamespace(op="apply", ids="Cx", include_idle=False, force_throwaway=False))
            self.assertIn("auto_cleanup.lock", str(e.exception.code))
        self.assertEqual(self.removed(self.run_auto()), ["a"])

    def test_policy_keys_are_read_and_clamped(self):
        conf = hq.auto_conf({"auto_cleanup": {"max_removes": 3, "max_remove_gb": 2.5, "max_run_s": 5,
                                              "max_load": True}})
        self.assertEqual((conf["max_removes"], conf["max_remove_gb"], conf["max_run_s"], conf["max_load"]),
                         (3, 2.5, 30, 30))
        self.assertEqual(hq.auto_conf({"auto_cleanup": {"max_removes": 1}})["max_removes"], 1)


D = 86_400_000
DEEP_OK = {"ignored": [], "cwd_procs": 0, "remote_ok": True}


class IdleLongAuto(CleanupRunBase):
    """An `idle_long` workspace (no merged PR) goes automatically only when policy sets idle_long_auto_d and nothing
    of it can be lost: never a dirty, unpushed, stashed or open-PR one, never with unknown or bad deep facts, and
    everything is checked again right before its removal."""
    IDLE_ON = {"auto_cleanup": {"enabled": True, "idle_long_auto_d": 7}}

    def setUp(self):
        super().setUp()
        self.data["deep"] = {}

    def idle(self, name, days=10, deep=DEEP_OK, **facts):
        path = self.wt(name, last=NOW - days * D)
        self.data["cleanup"][path] = CleanupTest.facts(None, **{"prs": [], **facts})
        if deep is not None:
            self.data["deep"][path] = deep
        return path

    def rm_paths(self, res):
        return [c[c.index("--worktree") + 1].removeprefix("path:") for c, _ in res["calls"]
                if c[1:3] == ["worktree", "rm"]]

    def test_off_unless_policy_sets_it_and_clamped(self):
        self.assertEqual(hq.auto_conf({})["idle_long_auto_d"], 0)
        got = [hq.auto_conf({"auto_cleanup": {"idle_long_auto_d": v}})["idle_long_auto_d"]
               for v in (1, 7, 1000, "7", True, -2, 0)]
        self.assertEqual(got, [3, 7, 365, 0, 0, 0, 0])
        path = self.idle("old", deep=lambda p: self.fail("off: no deep facts are read"))
        res = self.run_auto()  # enabled, but idle_long_auto_d unset
        self.assertEqual((self.removed(res), self.rm_paths(res)), ([], []))
        self.assertEqual(hq.cleanup_plan(AutoFixture(self.data), self.state(), {})["candidates"][0]["tier"],
                         "idle_long")
        self.assertIn("kept 1 idle workspace(s)", " ".join(res["lines"]))
        self.assertIn("--include-idle --ids " + hq.cleanup_cid(path), " ".join(res["lines"]))

    def test_a_clean_idle_workspace_with_nothing_to_lose_goes(self):
        path = self.idle("old")
        res = self.run_auto(self.IDLE_ON)
        self.assertEqual((self.removed(res), self.rm_paths(res)), (["old"], [path]))
        rm = next(c for c, _ in res["calls"] if c[1:3] == ["worktree", "rm"])
        self.assertNotIn("--force", rm)
        self.assertIn("idle_long_auto", " ".join(res["lines"]))

    def test_never_dirty_unpushed_stashed_open_pr_or_with_something_to_lose(self):
        ok = self.idle("ok")
        self.idle("dirty", dirty=2)
        self.idle("unpushed", unpushed=1)
        self.idle("stashed", stash=["stash@{0}: WIP on api/stashed: x"])
        self.idle("open-pr", prs=[{"number": 8, "state": "OPEN", "url": "u8", "headRefOid": "abc",
                                   "author": {"login": "me"}}])
        self.idle("child-pr", children_open=[{"number": 9}])
        self.idle("ahead", upstream_ahead=True)
        self.idle("young", days=5)
        self.idle("no-deep", deep=None)
        self.idle("deep-error", deep={"error": "lsof failed"})
        self.idle("env-file", deep={**DEEP_OK, "ignored": [".env"]})
        self.idle("procs", deep={**DEEP_OK, "cwd_procs": 1})
        self.idle("not-on-origin", deep={**DEEP_OK, "remote_ok": False})
        self.idle("remote-unknown", deep={**DEEP_OK, "remote_ok": None})
        self.idle("ignored-unknown", deep={**DEEP_OK, "ignored": None})
        self.idle("held")
        self.state({"tasks": {}, "auto_cleanup": {"armed_ms": 0},
                    "holds": {"1": {"id": 1, "status": "open", "refs": ["held"]}}})
        res = self.run_auto({"auto_cleanup": {"enabled": True, "idle_long_auto_d": 7, "max_removes": 50}})
        self.assertEqual((self.removed(res), self.rm_paths(res)), (["ok"], [ok]))
        self.assertEqual(hq.idle_long_auto({"tier": "idle_long", "removable": True, "quiet_min": 10 * 1440,
                                            "path": "p", "workspace": "w"}, hq.auto_conf(self.IDLE_ON),
                                           {"error": "no deep facts"}, {}),
                         ["deep facts unavailable: no deep facts"])
        self.assertEqual(hq.src_deep_facts(object(), "p"), {"error": "no deep facts"})  # a source without them

    def test_facts_that_change_before_the_removal_stop_it(self):
        calls = {}

        def flips(path, after):
            def deep(p):
                calls[p] = calls.get(p, 0) + 1
                return DEEP_OK if calls[p] == 1 else after
            return deep
        busy = self.idle("busy")
        self.data["deep"][busy] = flips(busy, {**DEEP_OK, "cwd_procs": 2})
        dirty = self.idle("gets-dirty")

        def dirty_later(p):  # the plan sees it clean; by its removal a file changed
            self.data["cleanup"][dirty] = {**self.data["cleanup"][dirty], "dirty": 1}
            return DEEP_OK
        self.data["deep"][dirty] = dirty_later
        res = self.run_auto({"auto_cleanup": {"enabled": True, "idle_long_auto_d": 7, "max_removes": 50}})
        self.assertEqual((self.removed(res), self.rm_paths(res)), ([], []))
        text = " ".join(res["lines"])
        self.assertIn("skipped busy: idle_long_auto no longer holds", text)
        self.assertIn("skipped gets-dirty: it changed since the plan", text)

    def test_deep_facts_from_real_git(self):
        """remote_ok asks origin itself (a stale tracking ref is not enough), ignored work files are named and build
        output is not, a failed check is None (blocks), and lsof counts only processes inside the folder."""
        import shutil
        import subprocess
        import tempfile
        if not shutil.which("git"):
            self.skipTest("no git")
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "test@localhost",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "test@localhost"}

        def git(*a, cwd=None):
            subprocess.run(["git", *a], cwd=cwd, env=env, check=True, capture_output=True)
        origin, wt, other = str(tmp / "origin.git"), str(tmp / "old"), str(tmp / "other")
        git("init", "-q", "--bare", "-b", "main", origin)
        git("clone", "-q", origin, wt)
        git("checkout", "-q", "-b", "main", cwd=wt)
        (tmp / "old" / ".gitignore").write_text("node_modules/\n.env\n")
        git("add", ".gitignore", cwd=wt)
        git("commit", "-q", "-m", "base", cwd=wt)
        git("push", "-q", "-u", "origin", "main", cwd=wt)
        git("checkout", "-q", "-b", "api/feat", cwd=wt)
        git("commit", "-q", "--allow-empty", "-m", "work", cwd=wt)
        git("push", "-q", "-u", "origin", "api/feat", cwd=wt)
        (tmp / "old" / ".env").write_text("TOKEN=x\n")
        (tmp / "old" / "node_modules").mkdir()
        (tmp / "old" / "node_modules" / "a.js").write_text("")
        lsof = {"out": f"p11\nfcwd\nn{wt}\np12\nfcwd\nn{wt}-2\np13\nfcwd\nn{wt}/node_modules\n"}
        real_run = hq.run

        def run(cmd, *a, **kw):
            return (0, lsof["out"], "") if cmd[0] == "lsof" else real_run(cmd, *a, **kw)

        def deep(path=wt):
            with mock.patch.object(hq, "run", side_effect=run), \
                    mock.patch.dict(os.environ, {k: env[k] for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")}):
                return hq.live_deep_facts(path)
        (tmp / "old-2").mkdir()
        self.assertEqual(deep(), {"ignored": [".env"], "cwd_procs": 2, "remote_ok": True})  # not old-2's process
        git("remote", "set-url", "origin", str(tmp / "gone.git"), cwd=wt)
        self.assertIsNone(deep()["remote_ok"])  # origin unreachable: unknown, which blocks
        git("remote", "set-url", "origin", origin, cwd=wt)
        git("clone", "-q", origin, other)
        git("push", "-q", "origin", "--delete", "api/feat", cwd=other)
        self.assertIs(deep()["remote_ok"], False)  # the local origin/api/feat ref is stale: origin has no such branch
        lsof["out"] = ""
        self.assertIsNone(deep()["cwd_procs"])
        nothing = deep(str(tmp / "old-2"))  # not a repo
        self.assertEqual((nothing["ignored"], nothing["remote_ok"]), (None, None))
        self.assertTrue(hq.deep_block(nothing))

    def test_the_kept_line_goes_to_the_owner_once_a_week(self):
        self.idle("dirty", dirty=1)
        self.assertIn("kept 1 idle workspace(s)", " ".join(self.run_auto(self.IDLE_ON)["lines"]))
        self.assertEqual(self.state()["auto_cleanup"]["kept_report_ms"], NOW)
        hq._clock["now"] = NOW + D
        self.assertNotIn("kept", " ".join(self.run_auto(self.IDLE_ON)["lines"]))
        hq._clock["now"] = NOW + 8 * D
        self.assertIn("kept 1 idle workspace(s)", " ".join(self.run_auto(self.IDLE_ON)["lines"]))


class StrayWorktrees(CleanupRunBase):
    """A folder under the workspaces root that Orca does not know: a git worktree of a main checkout with nothing to
    lose is a `stray_clean` row, removed only through `cleanup apply --ids` with `git worktree remove` (no --force);
    auto-cleanup never removes one. Everything else is listed for a manual look."""

    def setUp(self):
        super().setUp()
        self.data["deep"], self.data["strays"] = {}, {}
        self.main = str(self.tmp / "src" / "web-app")
        self.wt("known")  # Orca lists something: an empty list would make every folder a stray

    def stray(self, name, days=10, deep=DEEP_OK, info=True, **facts):
        path = self.root / "web-app" / name
        path.mkdir(parents=True)
        if info:
            self.data["strays"][str(path)] = {"main": self.main, "branch": f"api/{name}", "head": "abc",
                                              "quiet_min": days * 1440, **(info if isinstance(info, dict) else {})}
        self.data["cleanup"][str(path)] = CleanupTest.facts(None, **{"prs": [], **facts})
        if deep is not None:
            self.data["deep"][str(path)] = deep
        return str(path)

    def plan(self, only=None):
        return {c["workspace"]: c for c in hq.cleanup_plan(AutoFixture(self.data), self.state(), {}, only)["candidates"]
                if c.get("unregistered")}

    def apply(self, ids):
        """What `hq.py cleanup apply --ids` does: every check again (plan with only=ids), then one removal each."""
        calls = []

        def fake_run(cmd, timeout=30, cwd=None, input=None):
            calls.append(cmd)
            return 0, "", ""
        src = AutoFixture(self.data)
        with mock.patch.object(hq, "DRY_RUN", False), mock.patch.object(hq, "run", side_effect=fake_run):
            res = [hq.cleanup_apply_one(c, SimpleNamespace(include_idle=False, force_throwaway=False, dry_run=False),
                                        src)
                   for c in hq.cleanup_plan(src, self.state(), {}, only=set(ids))["candidates"]]
        removes = [c for c in calls if "worktree" in c and ("remove" in c or "rm" in c)]
        return res, removes

    def test_a_clean_stray_worktree_is_removed_only_on_apply_without_force(self):
        path = self.stray("old-fix")
        row = self.plan()["old-fix"]
        self.assertEqual((row["tier"], row["removable"], row["sibling_of"]), ("stray_clean", True, self.main),
                         row["blockers"])
        res, removes = self.apply([row["id"]])
        self.assertEqual([r["ok"] for r in res], [True])
        self.assertEqual(removes, [["git", "-C", self.main, "worktree", "remove", path]])

    def test_never_dirty_unpushed_open_pr_or_with_something_to_lose(self):
        ok = self.stray("ok")
        names = {"dirty": dict(dirty=1), "unpushed": dict(unpushed=2),
                 "open-pr": dict(prs=[{"number": 8, "state": "OPEN", "url": "u8", "headRefOid": "abc",
                                       "author": {"login": "me"}}]),
                 "pr-lookup-failed": dict(prs={"error": "gh: not logged in"}),
                 "child-pr": dict(children_open=[{"number": 9}]),
                 "stashed": dict(stash=["stash@{0}: WIP on api/stashed: x"]),
                 "env-file": dict(ignored_kept=[".env"]), "ahead": dict(upstream_ahead=True)}
        for name, facts in names.items():
            self.stray(name, **facts)
        self.stray("young", days=2)
        self.stray("not-git", info=False)
        self.stray("detached", info={"branch": ""})
        self.stray("no-deep", deep=None)
        self.stray("deep-error", deep={"error": "lsof failed"})
        self.stray("procs", deep={**DEEP_OK, "cwd_procs": 1})
        self.stray("not-on-origin", deep={**DEEP_OK, "remote_ok": False})
        self.stray("held")
        self.stray("tasked")
        self.stray("protected")
        self.state({"tasks": {"T1": {"status": "running", "workspace": "tasked"}}, "auto_cleanup": {"armed_ms": 0},
                    "holds": {"1": {"id": 1, "status": "open", "refs": ["held"]}}})
        with mock.patch.object(hq, "PROTECTED_ROOTS", (self.root / "web-app" / "protected",)):
            rows = self.plan()
            self.assertEqual({n for n, c in rows.items() if c["removable"]}, {"ok"})
            self.assertTrue(all(rows[n]["blockers"] for n in rows if n != "ok"))
            res, removes = self.apply([c["id"] for c in rows.values()])
        self.assertEqual(sorted(r["workspace"] for r in res if r["ok"]), ["ok"])
        self.assertEqual(removes, [["git", "-C", self.main, "worktree", "remove", ok]])
        self.assertIn("PR #8 is still open", rows["open-pr"]["blockers"])

    def test_auto_cleanup_never_removes_a_stray(self):
        self.stray("old-fix")
        self.assertTrue(self.plan()["old-fix"]["removable"])
        with mock.patch.object(AutoFixture, "stray_info", side_effect=AssertionError("the run assesses no stray")):
            res = self.run_auto({"auto_cleanup": {"enabled": True, "idle_long_auto_d": 3}})
        self.assertEqual(self.removed(res), ["known"])  # the merged Orca workspace goes; the stray stays
        self.assertFalse([c for c, _ in res["calls"] if "remove" in c or any("old-fix" in str(x) for x in c)])

    def test_an_empty_orca_list_assesses_no_folder_and_deep_facts_wait_for_the_cheap_checks(self):
        self.stray("old-fix")
        self.data["worktrees"] = []
        plan = hq.cleanup_plan(AutoFixture(self.data), self.state(), {})
        self.assertEqual(plan["candidates"], [])
        self.assertEqual([Path(d).name for d in plan["unregistered_dirs"]], ["old-fix"])  # listed for a manual look
        self.wt("known")
        self.stray("dirty", dirty=1, deep=lambda p: self.fail("a blocked row needs no lsof or ls-remote"))
        self.assertFalse(self.plan()["dirty"]["removable"])
        self.assertEqual(set(self.plan(only={hq.cleanup_cid(str(self.root / "web-app" / "old-fix"))})), {"old-fix"})

    def test_stray_info_from_real_git(self):
        import shutil
        import subprocess
        import tempfile
        if not shutil.which("git"):
            self.skipTest("no git")
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "test@localhost",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "test@localhost"}

        def git(*a):
            subprocess.run(["git", *a], env=env, check=True, capture_output=True)
        git("init", "-q", "-b", "main", str(tmp / "main"))
        git("-C", str(tmp / "main"), "commit", "-q", "--allow-empty", "-m", "base")
        git("-C", str(tmp / "main"), "worktree", "add", "-q", "-b", "api/fix", str(tmp / "ws" / "fix"))
        git("clone", "-q", str(tmp / "main"), str(tmp / "ws" / "clone"))
        (tmp / "ws" / "plain").mkdir()
        with mock.patch.dict(os.environ, {k: env[k] for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")}):
            info = hq.live_stray_info(str(tmp / "ws" / "fix"))
            self.assertEqual(Path(info["main"]).resolve(), (tmp / "main").resolve())
            self.assertEqual(info["branch"], "api/fix")
            self.assertIsNotNone(info["quiet_min"])
            self.assertIsNone(hq.live_stray_info(str(tmp / "ws" / "clone")))  # its own .git folder: not a worktree
            self.assertIsNone(hq.live_stray_info(str(tmp / "ws" / "plain")))


class ReportedNotClosedRecall(TempState):
    """An acked result from before the result gate is still listed by recall until `task close`."""

    def test_recall_lists_an_acked_result_the_gate_does_not_hold(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"result_gate_since_ms": 2_000, "tasks": {
            "T3": {"id": "T3", "title": "Old fix", "status": "reported", "result_ms": 1_000,
                   "result": "HQ-RESULT: done — fixed"}}}))
        self.assertEqual(hq.results_undelivered(hq.load_state()), [])
        rec = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=5, no_deja=True)))
        self.assertIn("## Task results acked but not closed (1)", rec)
        self.assertIn("hq.py task close --id T3", rec)


class SpawnEnv(TempState):
    """The detached auto-cleanup keeps HQ's own pane ids (child_env drops ORCA_*), so terminal_closes still skips
    HQ's pane."""

    def test_the_spawned_run_keeps_hqs_pane_ids(self):
        seen = {}

        def popen(cmd, **kw):
            seen.update(kw["env"])
            return mock.Mock(pid=1)
        env = {"ORCA_PANE_KEY": "tab:leaf", "ORCA_TERMINAL_HANDLE": "term_hq", "ORCA_OTHER": "x"}
        with mock.patch.dict(os.environ, env), mock.patch.object(hq.subprocess, "Popen", side_effect=popen):
            _REAL_POPEN(["py", "hq.py", "auto-cleanup"], self.tmp / "auto-cleanup.log")
        self.assertEqual((seen.get("ORCA_PANE_KEY"), seen.get("ORCA_TERMINAL_HANDLE")), ("tab:leaf", "term_hq"))
        self.assertNotIn("ORCA_OTHER", seen)
        self.assertEqual(seen["OPENHQ_STATE"], str(self.tmp))


class WatchdogLaunchAgent(unittest.TestCase):
    """The optional watchdog LaunchAgent template (kit checkout only): a valid plist once its placeholders are
    filled, a real tick (no dry run) every 5 min with orca on PATH, off until the user loads it."""
    PLIST = _KIT / "templates" / "watchdog" / "openhq.watchdog.plist"

    def test_the_template_parses_and_runs_a_watchdog_tick_every_5_min(self):
        if not self.PLIST.is_file():
            self.skipTest("installed copy: no kit templates")
        import plistlib
        raw = self.PLIST.read_text()
        self.assertEqual(set(re.findall(r"__[A-Z_]+__", raw)), {"__HOME__", "__PYTHON__", "__ORCA_DIR__"})
        body = raw.split("-->", 1)[1]
        self.assertNotIn("--", raw.split("<!--", 1)[1].split("-->", 1)[0])  # XML comments may not hold "--"
        d = plistlib.loads(raw.replace("__HOME__", "/h").replace("__PYTHON__", "/py").replace("__ORCA_DIR__", "/o")
                           .encode())
        self.assertEqual(d["Label"], "openhq.watchdog")
        self.assertEqual(d["ProgramArguments"], ["/py", "/h/.claude/skills/openhq/scripts/hq.py", "watchdog"])
        self.assertEqual(d["StartInterval"], 300)
        self.assertTrue(d["EnvironmentVariables"]["PATH"].startswith("/o:"))
        self.assertNotIn("RunAtLoad", body)
        self.assertTrue(d["Label"].startswith(hq.MONITOR_OWNER_PREFIXES))  # the launchd self-check sees it
        inst = (_KIT / "installer" / "install.py").read_text()
        self.assertIn('"templates" / "watchdog"', inst)


class CompactRules(TempState):
    """Owner rules ride every compaction: PreCompact lists them, PostCompact checks the summary (id and quote apart)
    and journals the misses, SessionStart re-injects them under 1.5 KB with LOST first."""

    def rule(self, text, days_ago=0, **extra):
        return hq.timeline(text, None, "note", ts_ms=hq.now_ms() - int(days_ago * 86_400_000),
                           extra={"rule": True, **extra})

    def payload(self, **kw):
        return mock.patch.object(hq, "hook_payload", return_value=kw)

    def hq_scope(self):
        return mock.patch.object(hq, "compact_scope", return_value="hq")

    def test_active_set_newest_first_superseded_and_old_out(self):
        old = self.rule('Owner: "an old rule about the task queue"', days_ago=40)
        perm = self.rule('Owner: "a permanent rule, always listed"', days_ago=90, permanent=True)
        a = self.rule('Owner: "run the linter before each push"', days_ago=1,
                      enforced_by={"kind": "test", "ref": "SomeTest"})
        gone = self.rule('Owner: "to be replaced"', days_ago=0.5)
        hq.timeline("replaces it", None, "note", supersedes=gone, extra={"rule": True})
        plain = hq.timeline("not a rule", None, "note")
        ids = [e["id"] for e in hq.active_rules()]
        for x in (old, gone, plain):
            self.assertNotIn(x, ids)
        self.assertIn(perm, ids)
        self.assertLess(ids.index(a), ids.index(perm))  # newest first
        self.assertEqual(hq.rule_quote(next(e for e in hq.active_rules() if e["id"] == a)),
                         "run the linter before each push")
        out = io_capture(lambda: hq.cmd_rules(SimpleNamespace(active=True, full=False, max_bytes=None, json=False)))
        self.assertIn(f'- {a} · ', out)
        self.assertIn('"run the linter before each push" · test:SomeTest', out)
        self.assertIn(f"- {perm} · ", out)
        self.assertIn(" · permanent · ", out)
        guil = self.rule("Owner: \u00abnever skip the review step\u00bb, he said \u201cok\u201d")
        self.assertEqual(hq.rule_quote(next(e for e in hq.active_rules() if e["id"] == guil)),
                         "never skip the review step")  # the longest quote, whatever its marks
        self.assertEqual(hq.rule_quotes('Owner said "no" to merging; "never merge without review"'),
                         ["never merge without review"])  # a short quote keeps its own closing mark

    def test_note_permanent_needs_rule_and_is_stored(self):
        base = dict(text="Owner: \"keep it\"", repo=None, at=None, supersedes=None, verdict=None, about=None,
                    event=None, source=None, correction=None)
        with self.assertRaises(SystemExit):
            hq.cmd_note(SimpleNamespace(**base, rule=False, permanent=True))
        io_capture(lambda: hq.cmd_note(SimpleNamespace(**base, rule=True, permanent=True)))
        self.assertTrue(hq.active_rules()[0].get("permanent"))

    def test_listing_and_session_start_stay_inside_the_preview(self):
        for i in range(40):  # Multibyte punctuation exercises the byte budget.
            self.rule(f'Owner {i}: "Rule number {i} — keep the release notes short and clear, always write a changelog entry '
                      f'and attach evidence for the tests that passed before you request a review."', days_ago=i * 0.1)
        lines, listed = hq.rules_active_lines(hq.active_rules())
        self.assertLessEqual(len("\n".join(lines).encode()), hq.RULES_ACTIVE_BYTES)
        self.assertTrue(lines[-1].startswith(f"- …+{40 - len(listed)} more active rules"))
        hq.compact_lost_file().write_text(json.dumps({"s1": {"ms": hq.now_ms(), "lost": [listed[0]["id"]], "id_only": []}}))
        with self.hq_scope(), self.payload(source="compact", session_id="s1"):
            out = io_capture(lambda: hq.cmd_hook_rules_start(SimpleNamespace()))
        self.assertTrue(out.startswith("LOST IN SUMMARY: "))
        head = out.encode()[:2000].decode(errors="ignore")  # what a 2 KB preview would keep
        self.assertIn(lines[-1], head)  # every listed rule and the count line come before the 2 KB mark
        self.assertIn("Reply contract", out)
        self.assertIn(hq.T("none"), out)
        self.assertLess(len(out), 10_000)  # inline, never persisted to a file
        with self.hq_scope(), self.payload():
            pre = io_capture(lambda: hq.cmd_hook_precompact(SimpleNamespace()))
        self.assertTrue(pre.startswith("Keep these owner rules verbatim in the summary"))
        self.assertLess(len(pre), 10_000)

    def test_summary_missing_a_rule_is_journalled_and_lost_line_shows_once(self):
        kept = self.rule('Owner: "Write the changelog entry with every change"')
        idonly = self.rule('Owner: "Run the linter before each push"')
        lost = self.rule('Owner: "Keep the release notes short and plain"')
        tr = self.tmp / "t.jsonl"
        tr.write_text("")
        summary = (f"Summary: rules kept: {kept} \u00abwrite the changelog   entry with every change\u00bb; {idonly} "
                   "lint before pushing (reworded).")
        with self.hq_scope(), self.payload(compact_summary=summary, session_id="s1", trigger="manual",
                                           transcript_path=str(tr)):
            self.assertEqual(io_capture(lambda: hq.cmd_hook_postcompact(SimpleNamespace())), "")
        row = [json.loads(l) for l in hq.ACTIONS_LOG.read_text().splitlines()][-1]
        self.assertEqual(row["action"], "compact_rules")
        self.assertEqual((row["kept_quote"], row["id_only"], row["lost"]), (1, [idonly], [lost]))
        self.assertEqual(set(row["listed_ids"]), {kept, idonly, lost})
        self.assertNotIn("test", row)
        with self.hq_scope(), self.payload(source="compact", session_id="other"):  # another HQ session: not its miss
            self.assertNotIn("LOST", io_capture(lambda: hq.cmd_hook_rules_start(SimpleNamespace())))
        with self.hq_scope(), self.payload(source="compact", session_id="s1"):
            out = io_capture(lambda: hq.cmd_hook_rules_start(SimpleNamespace()))
        first = out.splitlines()[0]
        self.assertIn(lost, first)
        self.assertIn("Keep the release notes short", first)
        self.assertIn(f"quote reworded (id kept) for {idonly}", out)
        self.assertFalse(hq.compact_lost_file().exists())
        with self.hq_scope(), self.payload(source="compact", session_id="s1"):
            self.assertNotIn("LOST", io_capture(lambda: hq.cmd_hook_rules_start(SimpleNamespace())))
        line = hq.compact_metric_line(hq.read_log_rows())
        self.assertIn("rules lost by the summary 1, id only (quote reworded) 1, quote kept 1", line)
        out = io_capture(lambda: hq.cmd_stats(SimpleNamespace(since="1d", include_test=False)))
        self.assertIn("compaction rules: 1 compactions", out.splitlines()[-1])

    def test_lost_line_capped_when_every_rule_is_lost(self):
        ids = [self.rule(f'Owner {i}: "rule number {i}: never move a task to tomorrow without a real reason"',
                         days_ago=i * 0.1) for i in range(90)]
        with self.hq_scope(), self.payload(compact_summary="nothing kept", session_id="s9"):
            hq.cmd_hook_postcompact(SimpleNamespace())
        with self.hq_scope(), self.payload(source="compact", session_id="s9"):
            out = io_capture(lambda: hq.cmd_hook_rules_start(SimpleNamespace()))
        lost = out.splitlines()[0]
        self.assertLess(len(lost.encode()), hq.COMPACT_LOST_BYTES + 1_200)  # quotes capped, the rest ids only
        self.assertIn("rules --active --full", lost)
        _, listed = hq.rules_active_lines(hq.active_rules(), hq.RULES_PRECOMPACT_CHARS, chars=True)
        self.assertTrue(all(e["id"] in lost for e in listed))  # every listed id still named
        self.assertLess(len(out.encode()), 10_000)

    def test_lost_marks_of_two_sessions_and_the_older_flat_format(self):
        lost = self.rule('Owner: "Keep the release notes short"')
        hq.compact_lost_file().write_text(json.dumps({"ms": hq.now_ms(), "lost": [lost], "id_only": []}))  # v0.3.0
        with self.hq_scope(), self.payload(source="compact", session_id="s1"):
            self.assertNotIn("LOST", io_capture(lambda: hq.cmd_hook_rules_start(SimpleNamespace())))
        self.assertFalse(hq.compact_lost_file().exists())  # the old flat file is dropped, never a crash
        for sid in ("a", "b"):
            with self.hq_scope(), self.payload(compact_summary="nothing kept", session_id=sid):
                hq.cmd_hook_postcompact(SimpleNamespace())
        self.assertEqual(set(json.loads(hq.compact_lost_file().read_text())), {"a", "b"})
        with self.hq_scope(), self.payload(source="compact", session_id="a"):
            self.assertIn(lost, io_capture(lambda: hq.cmd_hook_rules_start(SimpleNamespace())))
        self.assertEqual(set(json.loads(hq.compact_lost_file().read_text())), {"b"})  # b keeps its own line
        with self.hq_scope(), self.payload(source="compact", session_id="c"), \
                mock.patch.object(hq, "write_lost_marks", side_effect=AssertionError("rewrote another's marker")):
            self.assertNotIn("LOST", io_capture(lambda: hq.cmd_hook_rules_start(SimpleNamespace())))
        self.assertFalse(hq.compact_lost_file().with_suffix(".tmp").exists())
        with self.hq_scope(), self.payload(compact_summary="nothing kept"):  # no session id: nothing to key it by
            hq.cmd_hook_postcompact(SimpleNamespace())
        self.assertEqual(set(json.loads(hq.compact_lost_file().read_text())), {"b"})

    def test_quote_match_ignores_marks_case(self):
        r = self.rule("Owner: «Read this»")
        res = hq.rules_in_summary("summary: READ THIS", hq.active_rules())
        self.assertEqual(res["quote"], [r])

    def test_test_rows_tagged_and_kept_out_of_stats(self):
        self.rule('Owner: "a rule"')
        with mock.patch.dict(os.environ, {hq.COMPACT_TEST_ENV: "1"}), \
                self.payload(compact_summary="nothing", session_id="s2"):
            hq.cmd_hook_postcompact(SimpleNamespace())
        row = [json.loads(l) for l in hq.ACTIONS_LOG.read_text().splitlines()][-1]
        self.assertTrue(row["test"])
        self.assertIn("compact_summary", row["payload_keys"])
        self.assertIn("no compactions journalled", hq.compact_metric_line(hq.read_log_rows()))
        hq.compact_lost_file().unlink()
        with self.payload(session_id="s3"), mock.patch.dict(os.environ, {hq.COMPACT_TEST_ENV: "1"}):
            hq.cmd_hook_postcompact(SimpleNamespace())  # no compact_summary key: nothing to judge, no false loss
        self.assertEqual(sum(1 for l in hq.ACTIONS_LOG.read_text().splitlines() if "compact_rules" in l), 1)
        self.assertFalse(hq.compact_lost_file().exists())
        self.assertIn("1 compactions", hq.compact_metric_line(hq.read_log_rows(), include_test=True))

    def test_presence_in_context_read_from_the_transcript(self):
        a, b = self.rule('Owner: "one"'), self.rule('Owner: "other"')
        tr = self.tmp / "t.jsonl"
        rows = [{"type": "user", "message": {"content": f"old context {b}"}},
                {"type": "system", "subtype": "compact_boundary"},
                {"type": "user", "isCompactSummary": True, "message": {"content": "Summary: nothing"}},
                {"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [f"- {a} · rule"]}},
                {"type": "assistant", "message": {"content": f"later {b}"}}]
        tr.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        hq.log_action({"action": "compact_rules", "transcript": str(tr), "active": 2, "listed": 2,
                       "listed_ids": [a, b], "kept_quote": 0, "id_only": [], "lost": [a, b]})
        m = hq.compact_metric(hq.read_log_rows())
        self.assertEqual((m["ctx_checked"], m["ctx_present"], m["ctx_of"]), (1, 1, 2))  # b only before/after

    def test_each_row_is_scored_against_its_own_compaction_and_active_ids(self):
        a, b, c = self.rule('Owner: "one"'), self.rule('Owner: "other"'), self.rule('Owner: "third"')
        tr = self.tmp / "t.jsonl"
        t1, t2 = 1_795_200_000, 1_795_210_000
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))
        rows = [{"type": "system", "subtype": "compact_boundary", "timestamp": iso(t1)},
                {"type": "user", "isCompactSummary": True, "message": {"content": f"first: {a} {b}"}},
                {"type": "assistant", "message": {"content": "x"}},
                {"type": "system", "subtype": "compact_boundary", "timestamp": iso(t2)},
                {"type": "user", "isCompactSummary": True, "message": {"content": f"second: {a}"}},
                {"type": "assistant", "message": {"content": "y"}}]
        tr.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        loc = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t))
        for t in (t1, t2):
            with open(hq.ACTIONS_LOG, "a") as f:
                f.write(json.dumps({"ts": loc(t + 1), "action": "compact_rules", "transcript": str(tr), "active": 3,
                                    "listed": 2, "listed_ids": [a, b], "active_ids": [a, b, c], "kept_quote": 0,
                                    "id_only": [], "lost": []}) + "\n")
        m = hq.compact_metric(hq.read_log_rows())
        self.assertEqual((m["ctx_checked"], m["ctx_present"], m["ctx_of"]), (2, 3, 6))  # 2/3 then 1/3, over ACTIVE

    def test_precompact_listing_counts_chars(self):
        for i in range(90):
            self.rule(f'Owner {i}: "Rule {i} — keep the release notes short — “what” → “why” → “proof” — ✓✓✓✓✓✓✓✓✓✓"',
                      days_ago=i * 0.1)
        with self.hq_scope(), self.payload():
            pre = io_capture(lambda: hq.cmd_hook_precompact(SimpleNamespace()))
        self.assertLess(len(pre), 10_000)
        self.assertGreater(len(pre.encode()), 10_000)  # bytes would have cut it short; the cap is in chars

    def test_silent_outside_the_hq_session(self):
        self.rule('Owner: "a rule"')
        env = {"CLAUDE_PROJECT_DIR": str(self.tmp), hq.COMPACT_TEST_ENV: ""}
        with self.payload(cwd=str(self.tmp)), mock.patch.dict(os.environ, env):
            self.assertIsNone(hq.compact_scope({"cwd": str(self.tmp)}))  # not the HQ home
            for fn in (hq.cmd_hook_precompact, hq.cmd_hook_postcompact, hq.cmd_hook_rules_start):
                self.assertEqual(io_capture(lambda: fn(SimpleNamespace())), "")
        self.assertFalse(hq.ACTIONS_LOG.exists())
        with mock.patch.object(hq, "HQ_HOME", self.tmp), mock.patch.dict(os.environ, env):
            self.assertEqual(hq.compact_scope({"cwd": str(self.tmp)}), "hq")
            with mock.patch.object(hq, "task_session", return_value=True):  # a task agent in the home: silent
                self.assertIsNone(hq.compact_scope({"cwd": str(self.tmp)}))
        with mock.patch.object(hq, "active_rules", side_effect=RuntimeError("boom")), self.hq_scope(), self.payload():
            for fn in (hq.cmd_hook_precompact, hq.cmd_hook_postcompact, hq.cmd_hook_rules_start):
                self.assertEqual(io_capture(lambda: fn(SimpleNamespace())), "")  # a failing hook prints nothing

    def test_prompt_hook_prints_a_lost_line_session_start_missed(self):
        lost = self.rule('Owner: "Keep the release notes short"')
        hq.compact_lost_file().write_text(json.dumps({"s1": {"ms": hq.now_ms(), "lost": [lost], "id_only": []}}))
        with mock.patch.object(hq, "is_hq_home", return_value=True), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"prompt": "hi", "session_id": "s1"}))):
            out = io_capture(lambda: hq.cmd_hook_prompt(SimpleNamespace()))
        self.assertIn("LOST IN SUMMARY", json.loads(out)["hookSpecificOutput"]["additionalContext"])
        self.assertFalse(hq.compact_lost_file().exists())
        hq.compact_lost_file().write_text(json.dumps({"s1": {"ms": hq.now_ms(), "lost": [lost], "id_only": []}}))
        with mock.patch.object(hq, "is_hq_home", return_value=True), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"prompt": "no, I told you: leave that repo",
                                                                         "session_id": "s1"}))):
            ctx = json.loads(io_capture(lambda: hq.cmd_hook_prompt(SimpleNamespace())))["hookSpecificOutput"][
                "additionalContext"]
        self.assertTrue(ctx.startswith("LOST IN SUMMARY"))
        self.assertIn("correction noted (", ctx)  # the correction is still recorded with a LOST line pending
        self.assertTrue(any(e.get("kind") == "correction" for e in hq.read_timeline(1, include_superseded=True)))

    def test_home_settings_template_wires_the_three_hooks(self):
        tpl = _KIT / "templates" / "home" / ".claude" / "settings.json"
        if not tpl.is_file():
            self.skipTest("installed copy: no kit templates")
        hooks = json.loads(tpl.read_text())["hooks"]
        cmds = {ev: [h["command"] for g in hooks.get(ev, []) for h in g["hooks"]] for ev in hooks}
        for ev, sub in (("PreCompact", "hook-precompact"), ("PostCompact", "hook-postcompact"),
                        ("SessionStart", "hook-rules-start")):
            self.assertTrue(any(sub in c and c.endswith("2>/dev/null || true") for c in cmds.get(ev, [])), ev)
        start = next(g for g in hooks["SessionStart"] if any("hook-rules-start" in h["command"] for h in g["hooks"]))
        self.assertEqual(start["matcher"], "compact")


import importlib.util  # noqa: E402
_spec = importlib.util.spec_from_file_location("hq_pipe_guard", HERE.parent / "scripts" / "hq_pipe_guard.py")
pipe_guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pipe_guard)


class PipeGuard(unittest.TestCase):
    """The HQ home's Bash guard: HQ reads the whole result of every hq.py write command, no shell expansion runs
    inside hq.py text, and slow commands get a long Bash timeout."""

    def test_hidden_write_output_is_denied(self):
        for cmd in ("python3 ~/.claude/skills/openhq/scripts/hq.py ack | tail -3",
                    "python3 ~/.claude/skills/openhq/scripts/hq.py ack >/dev/null 2>&1",
                    "python3 hq.py ack --snapshot s1 2>/dev/null",
                    "cd ~/openhq && python3 hq.py decision close --id 5 --outcome done --owner-quote go 2>&1 | head -5",
                    "python3 hq.py send --terminal t --text hi --reason r &>/dev/null",
                    "python3 hq.py start --shape ship --title x | tail -n 20",
                    "python3 hq.py mirror > /dev/null"):
            self.assertIsNotNone(pipe_guard.refusal(cmd), cmd)

    def test_reads_and_visible_output_stay_free(self):
        for cmd in ("python3 hq.py snapshot --format cycle | head -40", "python3 hq.py peek term_1 | tail -5",
                    "python3 hq.py task list | head", "python3 hq.py decision list | tail -20",
                    "python3 hq.py ack", "python3 hq.py ack > /tmp/ack.json; cat /tmp/ack.json",
                    "python3 hq.py ack; ls | tail -1", "git log | head",
                    'python3 hq.py note --rule --text "never pipe ack | tail" --enforced-by "gate:pipe-guard"',
                    "python3 hq.py send --terminal t --text 'no >/dev/null please' --reason r",
                    'echo "python3 hq.py ack | tail"'):
            self.assertIsNone(pipe_guard.refusal(cmd), cmd)

    def test_stderr_into_a_pipe_and_any_pipe_after_ack_are_denied(self):
        for cmd in ('cd ~/.claude/skills/openhq/scripts && python3 hq.py task close --id T7 --outcome done '
                    '--note "x" 2>&1 | python3 -c "import json,sys;print(json.load(sys.stdin))"',
                    "python3 hq.py send --terminal t --text hi --reason r |& cat",
                    'SID=$(python3 hq.py snapshot) && python3 hq.py ack --snapshot "$SID" | python3 -c "print(1)"'):
            self.assertIsNotNone(pipe_guard.refusal(cmd), cmd)
        for cmd in ('cd ~/.claude/skills/openhq/scripts && python3 hq.py task close --id T7 --outcome done '
                    '--note "x" | python3 -c "import json,sys;d=json.load(sys.stdin);print(d[\'id\'])"',  # stderr stays
                    "python3 hq.py note --help 2>&1 | grep -A2 verdict", "python3 hq.py ack || echo failed"):
            self.assertIsNone(pipe_guard.refusal(cmd), cmd)

    def test_backticks_in_hq_text_are_denied_outside_inert_quoting(self):
        bad = 'python3 hq.py start --shape ship --task "fix `gh pr view 9` output" --done "x"'
        self.assertIn("--task-file", pipe_guard.subst_refusal(bad))
        self.assertIsNotNone(pipe_guard.subst_refusal('Q=~/x/hq.py; python3 $Q send --terminal t --text "run `ls`"'))
        self.assertIsNotNone(pipe_guard.subst_refusal('python3 hq.py start --task "run $(gh pr view 9)" --done x'))
        self.assertIsNotNone(pipe_guard.subst_refusal(  # an apostrophe later in the command must not hide it
            'python3 hq.py start --task "1) before `gh pr merge` wait" --done "the owner\'s check passes"'))
        for ok in ("python3 hq.py start --task 'fix `gh pr view 9` output' --done x",
                   "cat > /tmp/t.md <<'EOF'\nfix `gh pr view 9`\nEOF\npython3 hq.py start --task-file /tmp/t.md --done x",
                   'python3 hq.py start --task "$(cat /tmp/t.md)" --done x',
                   'python3 hq.py note --text "head $(git rev-parse HEAD)"', 'echo "`date`" && python3 hq.py ack',
                   'python3 hq.py send --terminal t --text "a \\`b\\` c" --reason r'):
            self.assertIsNone(pipe_guard.subst_refusal(ok), ok)

    def test_slow_commands_need_a_long_timeout_or_background(self):
        start = "python3 ~/.claude/skills/openhq/scripts/hq.py start --repo-id r --name n --shape ship --title x"
        for cmd, timeout, bg in ((start, None, False), (start, 120000, False), ("cd ~/openhq && python3 hq.py "
                                 "auto-cleanup 2>&1", None, False), (f"{start}; {start}", 200000, False)):
            self.assertIsNotNone(pipe_guard.slow_refusal(cmd, timeout, bg), cmd)
        self.assertIn("run_in_background", pipe_guard.slow_refusal(start, None, False))
        self.assertIn("run_in_background", pipe_guard.slow_refusal(start, 600000, False))  # a start: any timeout
        self.assertIn("600000", pipe_guard.slow_refusal("python3 hq.py auto-cleanup", None, False))
        for cmd in ("Q=~/.claude/skills/openhq/scripts/hq.py\npython3 $Q start --repo-id r --name n --shape ship",
                    "Q=~/.claude/skills/openhq/scripts/hq.py; R=5 \npython3 $Q start --repo-id $R "
                    "--name retro-apply 2>&1 | grep -E task; echo\npython3 $Q start --repo-id x --name y",
                    'H="$HOME/.claude/skills/openhq/scripts/hq.py"; python3 "$H" auto-cleanup',
                    "H=~/.claude/skills/openhq/scripts/hq.py; python3 ${H} start --name z"):
            self.assertIsNotNone(pipe_guard.slow_refusal(cmd, None, False), cmd)
        self.assertIsNone(pipe_guard.slow_refusal("Q=~/x/hq.py; python3 $Q snapshot; echo $QX start", None, False))
        self.assertIsNotNone(pipe_guard.refusal("H=~/s/hq.py; python3 $H ack --snapshot s 2>&1 | head -c 60"))
        for cmd, timeout, bg in (("python3 hq.py auto-cleanup", 600000, False), (start, None, True),
                                 ("python3 hq.py snapshot", None, False),
                                 ('python3 hq.py note --text "never hq.py start without a timeout"', None, False),
                                 ("python3 hq.py task list", None, False)):
            self.assertIsNone(pipe_guard.slow_refusal(cmd, timeout, bg), cmd)

    # every hq.py subcommand that is not in WRITE, with why: it changes no state HQ must read back, or a hook runs it
    FREE = {"snapshot", "peek", "pulse", "asks", "dossier", "memory-lint", "runbook", "relay", "rule-changes", "recall",
            "rules", "watchdog", "hook-result-gate", "hook-stop", "hook-prompt", "hook-precompact", "hook-postcompact",
            "hook-rules-start", "hook-pack-rules", "rule-on", "watch", "schedule-run", "monitor", "idle-prs", "stats", "suggest-rules", "log",
            "task-recall", "hook-task-precompact", "show"}

    def test_write_table_covers_every_subcommand(self):
        src = (HERE.parent / "scripts" / "hq_core.py").read_text()
        parts = re.split(r'sub\.add_parser\("([\w-]+)"', src)
        ops = {}
        for name, body in zip(parts[1::2], parts[2::2]):
            m = re.search(r'add_argument\("op", choices=\[([^\]]*)\]', body.split("sub.add_parser(")[0])
            ops[name] = set(re.findall(r'"([\w-]+)"', m.group(1))) if m else None
        ops.update({n: None for n in re.findall(r'\("([\w-]+)", cmd_\w+, "', src)})  # registered in a loop
        self.assertEqual(set(ops) - set(pipe_guard.WRITE) - self.FREE, set(), "classify the new subcommand")
        self.assertEqual((set(pipe_guard.WRITE) | self.FREE) - set(ops), set(), "a name hq.py does not have")
        for cmd, w in pipe_guard.WRITE.items():
            if w is not None:
                self.assertTrue(ops[cmd] and w <= ops[cmd], cmd)
                self.assertTrue(ops[cmd] - w, f"{cmd}: every op writes, use None")

    def test_the_hq_home_resolves_like_hq_py(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "home").write_text("/x/my-hq\n")
            with mock.patch.dict(os.environ, {"OPENHQ_HOME": "", "OPENHQ_CONFIG": d}):
                self.assertEqual(pipe_guard.hq_home(), Path("/x/my-hq"))
            with mock.patch.dict(os.environ, {"OPENHQ_HOME": "/y/hq", "OPENHQ_CONFIG": d}):
                self.assertEqual(pipe_guard.hq_home(), Path("/y/hq"))
        with mock.patch.dict(os.environ, {"OPENHQ_HOME": "", "OPENHQ_CONFIG": "/nonexistent"}):
            self.assertEqual(pipe_guard.hq_home(), Path("~/openhq").expanduser())

    def test_hook_only_in_the_hq_home_and_fails_open(self):
        def run(payload):
            buf = io.StringIO()
            with mock.patch.object(pipe_guard.sys, "stdin", io.StringIO(payload)), contextlib.redirect_stdout(buf), \
                    mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": ""}):
                pipe_guard.main()
            return buf.getvalue()
        bad = {"tool_input": {"command": "python3 hq.py ack | tail"}}
        with mock.patch.object(pipe_guard, "hq_home", lambda: Path("/tmp")):
            self.assertIn('"deny"', run(json.dumps({**bad, "cwd": "/tmp"})))
            slow = {"tool_input": {"command": "python3 hq.py start --name x", "timeout": 120000}, "cwd": "/tmp"}
            self.assertIn("run_in_background", run(json.dumps(slow)))
            self.assertIn('"deny"', run(json.dumps({**slow, "tool_input": {**slow["tool_input"], "timeout": 600000}})))
            self.assertEqual(run(json.dumps({**slow, "tool_input": {**slow["tool_input"], "run_in_background": True}})),
                             "")
            self.assertEqual(run(json.dumps({**bad, "cwd": "/elsewhere"})), "")
            self.assertEqual(run("not json"), "")

    def test_the_home_template_registers_it_for_bash(self):
        d = json.loads((HERE.parents[2] / "templates" / "home" / ".claude" / "settings.json").read_text())
        (g,) = [g for g in d["hooks"]["PreToolUse"] if any("hq_pipe_guard.py" in h["command"] for h in g["hooks"])]
        self.assertEqual(g["matcher"], "Bash")

    def test_start_task_file_is_the_exit(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "task.md"
            f.write_text("fix `gh pr view 9` output\n")
            args = SimpleNamespace(task=None, task_file=str(f))
            hq.start_task_file(args)
            self.assertEqual(args.task, "fix `gh pr view 9` output")
            with self.assertRaises(SystemExit):
                hq.start_task_file(SimpleNamespace(task="x", task_file=str(f)))
            with self.assertRaises(SystemExit):
                hq.start_task_file(SimpleNamespace(task=None, task_file=str(Path(d) / "missing.md")))


class OwnerSignedSend(TempState):
    """`send` refuses a text that speaks for the owner without the owner's words: an agent once got "Owner rules"
    the owner never said."""

    def send(self, text, quote=None, force=False):
        args = send_args(text=text, enter=True, force=force, owner_quote=quote, reason="test")
        buf = io.StringIO()
        with mock.patch.object(hq, "do_send", side_effect=lambda a: (0, {"ok": True, "typed": a.text})), \
                contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
            hq.cmd_send(args)
        return cm.exception.code, json.loads(buf.getvalue())

    def test_an_owner_signed_text_needs_the_owners_words(self):
        for text in ("Owner rules: no merges today.", "Done. Owner: stop the deploy.", "Owner says stop",
                     "Owner: stop"):
            code, out = self.send(text)
            self.assertEqual((code, out["ok"]), (2, False), text)
            self.assertIn("--owner-quote", out["refused"])
        for text in ("fix the owner's PR first", "see the Owner field in the form", "User wants to export CSV",
                     "User: clicks Save",
                     "Owner says \u00abno merges today\u00bb", "Owner says \u201cno merges\u201d"):
            self.assertEqual(self.send(text)[0], 0, text)
        code, out = self.send("Owner rules: no merges today.", quote="no merges today")
        self.assertEqual(code, 0)
        self.assertTrue(out["typed"].endswith("(owner: \u201cno merges today\u201d)"), out)
        self.assertEqual(self.send("Owner rules: x", force=True)[0], 0)  # --force after the user's yes


class SendMarker(TempState):
    """`send` puts «[from OpenHQ] » before a typed prompt, so a session's history tells HQ's relays from the owner's
    own words; dialog keys, slash and `!` commands, already-marked text and a plain shell go as they are."""

    def setUp(self):
        super().setUp()
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T7": {"id": "T7", "status": "running", "handle": "term_7",
                                                                "repo": "acme/app"}}}))

    def send(self, text, enter=True, interrupt=False, agent=True, **kw):
        args = SimpleNamespace(terminal="term_7", text=text, enter=enter, interrupt=interrupt, force=not agent,
                               user_asked=True, reason="r", confirm_s=1, no_render_retry=True, same_session=False,
                               **kw)
        seen, gated, pre = [], [], []
        real_gate = hq.owner_sig_refusal

        def gate(text, quote=None):
            gated.append(text)
            return real_gate(text, quote)
        term = {"handle": "term_7", **({"agentIdentity": "claude"} if agent else {})}
        screen = mock.Mock(**{"screen.return_value": {"tail": ["❯"], "draft": None}})
        with mock.patch.object(hq, "locate", return_value=(term, {"repo": "acme/app"}, {"state": "idle"} if agent else None)), \
                mock.patch.object(hq, "LiveSource", return_value=screen), \
                mock.patch.object(hq, "preflight", side_effect=lambda a, *r, **k: pre.append(a.text)), \
                mock.patch.object(hq, "fresh_session_refusal", return_value=None), \
                mock.patch.object(hq, "_deliver", side_effect=lambda a, *r: (seen.append(a.text), (0, {"delivered": "yes"}))[1]), \
                mock.patch.object(hq, "relay_record", return_value=None), \
                mock.patch.object(hq, "owner_sig_refusal", side_effect=gate), \
                mock.patch.object(hq, "DRY_RUN", False), contextlib.redirect_stdout(io.StringIO()):
            try:
                hq.cmd_send(args)
            except SystemExit:
                pass
        if pre and text and not str(text).startswith("[from"):
            self.assertFalse(str(pre[0]).startswith("[from OpenHQ] "))  # preflight judged the unmarked text
        return (seen or [None])[0], gated

    def test_a_typed_prompt_gets_the_marker_once(self):
        self.assertEqual(self.send("  T7: check the CI run")[0], "[from OpenHQ] T7: check the CI run")
        self.assertEqual(self.send("HQ: the review is in")[0], "[from OpenHQ] HQ: the review is in")
        marked = "[from OpenHQ] Task T7: read ~/hq/T7.md and do it."
        self.assertEqual(self.send(marked)[0], marked)  # start / pointer prompts are not marked twice
        self.assertIsNotNone(hq.TASK_PROMPT_RE.search(marked))

    def test_keys_slash_and_bang_commands_go_as_they_are(self):
        for text, enter in (("1", False), ("\r", False), ("\x1b", False), ("y", True), ("2", True),
                            ("/compact keep the rules", True), ("!git status", True), ("", True)):
            self.assertEqual(self.send(text, enter=enter)[0], text, repr(text))
        self.assertIsNone(self.send(None, enter=False, interrupt=True)[0])
        self.assertEqual(self.send("ls -la", agent=False)[0], "ls -la")  # a --force send into a plain shell

    def test_the_gates_see_the_unmarked_text_and_the_owner_quote_suffix_stays(self):
        sent, gated = self.send("Owner says: ship it", owner_quote="ship it")
        self.assertEqual(gated, ["Owner says: ship it (owner: “ship it”)"])
        self.assertEqual(sent, "[from OpenHQ] Owner says: ship it (owner: “ship it”)")

    def test_other_callers_type_unmarked_unless_they_ask(self):
        """The watchdog wake and start's pointer go through do_send without mark_source: typed as they are."""
        seen = []
        term = {"handle": "term_7", "agentIdentity": "claude"}
        args = SimpleNamespace(terminal="term_7", text="OpenHQ watchdog: no live watcher", enter=True,
                               interrupt=False, force=False, user_asked=True, reason="watchdog", confirm_s=0,
                               no_render_retry=True)
        with mock.patch.object(hq, "locate", return_value=(term, {"repo": "acme/app"}, {"state": "idle"})), \
                mock.patch.object(hq, "LiveSource", return_value=mock.Mock(**{"screen.return_value": {"tail": ["❯"]}})), \
                mock.patch.object(hq, "preflight", return_value=None), \
                mock.patch.object(hq, "fresh_session_refusal", return_value=None), \
                mock.patch.object(hq, "_deliver", side_effect=lambda a, *r: (seen.append(a.text), (0, {"delivered": "yes"}))[1]), \
                mock.patch.object(hq, "relay_record", return_value=None), mock.patch.object(hq, "DRY_RUN", False):
            hq.do_send(args)
        self.assertEqual(seen, ["OpenHQ watchdog: no live watcher"])


def _submit_receipt(stages=None, observation="supported", request="req-1"):
    send = {"handle": "term_x", "accepted": True, "bytesWritten": 45}
    if stages is not None:
        send["prompt"] = {"requestId": request, "stages": stages, "provider": "claude", "observation": observation}
    return json.dumps({"ok": True, "result": {"send": send, "mutation": {"requestId": request}}})


class WaitSubmitReceipt(TempState):
    """Text+Enter prompts go with --wait-submit and the receipt maps to delivered yes / queued; --interrupt with a
    prompt is split (Orca refuses --wait-submit with it); `orca agent read` confirms the transcript; peek shows it."""

    TEXT = "[from OpenHQ] do the next step"
    AGENT = {**DONE, "orcaSessionId": "sid-1", "prompt": "an older prompt", "paneKey": "p:1"}

    def setUp(self):
        super().setUp()
        p = mock.patch.object(hq, "AGENT_READ_GAP_S", 0)
        p.start()
        self.addCleanup(p.stop)

    def deliver(self, receipts, reads=(), agent=AGENT, **kw):
        """Runs _deliver with run() answering `receipts` in order (send calls) and agent read answering `reads`."""
        ran, reads = [], list(reads)

        def run(cmd, timeout=30, **_):
            ran.append(cmd)
            if cmd[1:3] == ["terminal", "wait"]:
                return 0, json.dumps({"ok": True, "result": {"wait": {"satisfied": True}}}), ""
            return receipts.pop(0)

        def oj(args, timeout=30):
            self.assertEqual(args[:2], ["agent", "read"])
            self.assertEqual(args[2], "orca_session_id:sid-1")
            r = reads.pop(0) if reads else []
            if isinstance(r, Exception):
                raise r
            return {"entries": r, "state": "working"}
        a = send_args(**{"text": self.TEXT, "enter": True, "confirm_s": 0, **kw})
        with mock.patch.object(hq, "run", run), mock.patch.object(hq, "orca_json", oj), \
                mock.patch.object(hq, "safe_log", return_value=None):
            code, payload = hq._deliver(a, {"action": "send"}, {"tail": [], "draft": None}, agent)
        return code, payload, [c for c in ran if c[1:3] == ["terminal", "send"]]

    def user(self, text):
        return [{"kind": "message", "role": "user", "text": text}, {"kind": "message", "role": "assistant", "text": ""}]

    def test_a_turn_start_is_yes_and_the_transcript_confirms_it(self):
        code, p, sends = self.deliver([(0, _submit_receipt(["input_accepted", "turn_started"]), "")],
                                      reads=[self.user(self.TEXT)])
        self.assertEqual((code, p["delivered"], p["transcript"]), (0, "yes", "seen"))
        self.assertEqual(sends[0][sends[0].index("--wait-submit") + 1], "15")
        self.assertNotIn("--interrupt", sends[0])
        self.assertEqual(p["submit"], ["input_accepted", "turn_started"])
        self.assertEqual(p["state_after"]["from"], "receipt")

    def test_a_turn_start_stays_yes_when_the_transcript_does_not_show_it(self):
        code, p, _ = self.deliver([(0, _submit_receipt(["input_accepted", "turn_started"]), "")],
                                  reads=[self.user("other"), self.user("other")])
        self.assertEqual((code, p["delivered"], p["transcript"]), (0, "yes", "not seen"))  # never a «no»: no resend

    def test_accepted_without_a_turn_start_is_queued_and_never_resent(self):
        code, p, sends = self.deliver([(0, _submit_receipt(["input_accepted"], request="r-9"), "")],
                                      reads=[self.user("other"), self.user("other")])
        self.assertEqual((code, p["delivered"], p["ok"]), (0, "queued", False))  # exit 0 as before: no caller retypes
        self.assertEqual(p["retry_request"], "r-9")
        self.assertIn("--retry-request r-9", p["detail"])
        self.assertEqual(len(sends), 1)
        self.assertIn("queued", hq.RELAYED)  # relayed like unknown; thread_deliver retries only «no»

    def test_queued_but_already_in_the_transcript_is_yes(self):
        code, p, _ = self.deliver([(0, _submit_receipt(["input_accepted"]), "")],
                                  reads=[[], self.user(self.TEXT)])  # the transcript lags one read
        self.assertEqual((code, p["delivered"], p["transcript"]), (0, "yes", "seen"))

    def test_interrupt_with_a_prompt_is_split_in_two_sends(self):
        code, p, sends = self.deliver([(0, json.dumps({"ok": True, "result": {"send": {"accepted": True}}}), ""),
                                       (0, _submit_receipt(["input_accepted", "turn_started"]), "")],
                                      reads=[self.user(self.TEXT)], interrupt=True)
        self.assertEqual((code, p["delivered"], p["path"]), (0, "yes", "split"))
        lone, prompt = sends
        self.assertIn("--interrupt", lone)
        self.assertNotIn("--text", lone)
        self.assertNotIn("--interrupt", prompt)
        self.assertIn("--wait-submit", prompt)
        self.assertEqual(prompt[prompt.index("--text") + 1], self.TEXT)
        self.assertNotIn("interrupted", p)

    def test_a_failed_interrupt_types_nothing(self):
        code, p, sends = self.deliver([(1, json.dumps({"ok": False, "error": {"code": "x"}}), "")], interrupt=True)
        self.assertEqual((code, p["delivered"]), (1, "no"))
        self.assertEqual(len(sends), 1)
        self.assertIn("prompt was not typed", p["detail"])

    def test_a_split_whose_prompt_did_not_start_says_the_agent_is_interrupted(self):
        _, p, _ = self.deliver([(0, json.dumps({"ok": True, "result": {"send": {"accepted": True}}}), ""),
                                (0, _submit_receipt(["input_accepted"]), "")], reads=[[], []], interrupt=True)
        self.assertEqual((p["delivered"], p["interrupted"]), ("queued", True))

    def test_a_cli_refusal_of_the_flag_retries_once_without_it(self):
        refused = json.dumps({"ok": False, "error": {"code": "invalid_argument", "message": "--wait-submit …"}})
        code, p, sends = self.deliver([(1, refused, ""), (0, _submit_receipt(), "")], agent=DONE)
        self.assertEqual((code, p["delivered"]), (0, "yes"))  # no session id: the old exit-code rule
        self.assertIn("--wait-submit", sends[0])
        self.assertNotIn("--wait-submit", sends[1])
        self.assertEqual(p["transcript"], "skipped: no Orca session id yet")

    def test_a_plain_shell_keeps_the_exit_code_rule(self):
        code, p, _ = self.deliver([(0, _submit_receipt(["input_accepted"], observation="unsupported"), "")], agent=None)
        self.assertEqual((code, p["delivered"]), (0, "yes"))

    def test_an_unobserved_send_missing_from_the_transcript_warns(self):
        """Exit 0, nothing observed, the transcript never got the text: a warning, never a «no» (an agent whose
        transcript Orca cannot read must not fail every prompt)."""
        code, p, _ = self.deliver([(0, _submit_receipt(), "")], reads=[self.user("older"), self.user("older")])
        self.assertEqual((code, p["delivered"], p["transcript"]), (0, "yes", "not seen"))
        self.assertIn("never resend", p["warning"])

    def test_slash_commands_and_shell_lines_go_without_the_flag(self):
        """/clear and /compact start no turn: with the flag they would read «queued»."""
        for text in ("/clear", "/compact Keep verbatim: ids", "!ls"):
            code, p, sends = self.deliver([(0, _submit_receipt(), "")], agent=None, text=text)
            self.assertNotIn("--wait-submit", sends[0], text)
            self.assertEqual((code, p["delivered"]), (0, "yes"), text)

    def test_the_flag_retry_keeps_a_text_that_equals_the_wait(self):
        refused = json.dumps({"ok": False, "error": {"code": "invalid_argument", "message": "--wait-submit …"}})
        _, _, sends = self.deliver([(1, refused, ""), (0, _submit_receipt(), "")], agent=None, text="15 more minutes")
        self.assertEqual(sends[1][sends[1].index("--text") + 1], "15 more minutes")
        self.assertEqual(sends[1][-1], "--enter")

    def test_dialog_answers_and_lone_keys_never_get_the_flag(self):
        ran = []
        with mock.patch.object(hq, "run", lambda cmd, timeout=30, **_: (ran.append(cmd), (0, "{}", ""))[1]), \
                mock.patch.object(hq, "safe_log", return_value=None):
            hq._deliver(send_args(text="1", enter=False, confirm_s=0), {"action": "send"}, {"tail": [], "draft": None},
                        None)
            hq._deliver(send_args(interrupt=True, confirm_s=0), {"action": "send"}, {"tail": [], "draft": None}, None)
        self.assertTrue(all("--wait-submit" not in c for c in ran), ran)
        self.assertIn("--interrupt", ran[1])

    def test_transcript_check_skips_what_it_cannot_judge(self):
        boom = mock.Mock(side_effect=AssertionError("read"))
        self.assertEqual(hq.transcript_check(DONE, self.TEXT, read=boom), "skipped: no Orca session id yet")
        self.assertEqual(hq.transcript_check(self.AGENT, "2", read=boom), "skipped: not a prompt")
        self.assertEqual(hq.transcript_check(self.AGENT, "/compact", read=boom), "skipped: not a prompt")
        same = {**self.AGENT, "prompt": self.TEXT}
        self.assertTrue(hq.transcript_check(same, self.TEXT, read=boom).startswith("ambiguous"))
        failed = hq.transcript_check(self.AGENT, self.TEXT, read=mock.Mock(side_effect=RuntimeError("runtime_unavailable")))
        self.assertTrue(failed.startswith("skipped: runtime_unavailable"), failed)
        spaced = lambda a, timeout=0: {"entries": self.user("  [from OpenHQ]  do the next\nstep ")}
        self.assertEqual(hq.transcript_check(self.AGENT, self.TEXT, read=spaced), "seen")

    def test_peek_shows_the_transcript_and_falls_back_to_the_last_message(self):
        entries = [{"role": "user", "text": "fix it"}, {"role": "assistant", "text": "on it\nstep 1"},
                   {"role": "assistant", "text": ""}]
        lines = hq.transcript_tail(self.AGENT, 100, read=lambda a, timeout=0: {"entries": entries, "state": "working"})
        self.assertEqual(lines, ["transcript (working): last user: fix it", "last message: on it ⏎ step 1"])
        self.assertIsNone(hq.transcript_tail(DONE, 100, read=self.fail))
        self.assertIsNone(hq.transcript_tail(self.AGENT, 100, read=mock.Mock(side_effect=RuntimeError("x"))))
        agent = {**self.AGENT, "lastAssistantMessage": "from worktree ps"}

        class Src:
            def screen(self, h):
                return {"tail": ["❯ "], "draft": None}
        args = SimpleNamespace(handle="term_x", history=False, lines=5, message_chars=100)
        for tx, want in ((["transcript: last user: hi"], "transcript: last user: hi"), (None, "last message: from worktree ps")):
            buf = io.StringIO()
            with mock.patch.object(hq, "locate", return_value=(TERM, {"repo": "r", "displayName": "w"}, agent)), \
                    mock.patch.object(hq, "LiveSource", Src), mock.patch.object(hq, "transcript_tail", return_value=tx), \
                    contextlib.redirect_stdout(buf):
                hq.cmd_peek(args)
            self.assertIn(want, buf.getvalue())
            self.assertEqual("from worktree ps" in buf.getvalue(), tx is None)


class SendQueue(TempState):
    """`send --queue`: reference info for a running task waits for its agent's next idle moment; a relay that cannot
    be typed falls back to a due follow-up, never lost."""

    def _state(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({
            "tasks": {"T5": {"id": "T5", "status": "running", "handle": "term_5", "repo": "acme/app"}},
            "followups": {"3": {"id": 3, "status": "open", "due": "2026-01-20", "text": "tell T5 the config path"}}}))

    def send(self, **kw):
        args = SimpleNamespace(**{**dict(terminal="term_5", text="x", enter=True, interrupt=False, reason="r",
                                         force=False, user_asked=False, for_kind=None, owner_quote=None, queue=False,
                                         followup=None), **kw})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch.object(hq, "do_send", return_value=(0, {"ok": True})) as ds, \
                self.assertRaises(SystemExit) as e:
            hq.cmd_send(args)
        return e.exception.code, json.loads(buf.getvalue() or "{}"), ds

    IDLE = {"attention": [], "workspaces": [{"agents": [{"handle": "term_5", "state": "done"}]}]}
    BUSY = {"attention": [], "workspaces": [{"agents": [{"handle": "term_5", "state": "working"}]}]}

    def test_info_relay_queues_then_is_typed_when_idle_and_closes_its_followup(self):
        self._state()
        code, out, ds = self.send(text="The config is in /h/app/config.json.", queue=True, followup=3)
        self.assertEqual(code, 0, out)
        ds.assert_not_called()
        key = out["queued"]
        sent = []

        def sender(a):
            sent.append(a.text)
            return 0, {"ok": True}
        self.assertEqual(hq.thread_deliver(self.BUSY, sender), [])  # mid-turn: it waits
        res = hq.thread_deliver(self.IDLE, sender)
        self.assertEqual(res[0]["status"], "delivered")
        self.assertTrue(sent[0].startswith("[from OpenHQ] Task T5: info for your task"))
        st = hq.load_state()
        self.assertEqual((st["thread_queue"][key]["status"], st["followups"]["3"]["status"]), ("delivered", "done"))

    def test_a_relay_that_waits_too_long_falls_back_to_a_due_followup(self):
        self._state()
        _, out, _ = self.send(text="FYI: the staging DB is back.", queue=True)
        with hq.locked_state() as st:
            st["thread_queue"][out["queued"]]["queued_ms"] -= (hq.THREAD_QUEUE_MAX_MIN + 1) * 60_000
        res = hq.thread_deliver(self.BUSY, lambda a: (0, {}))
        self.assertEqual(res[0]["status"], "fallback")
        new = [f for f in hq.load_state()["followups"].values() if f["id"] != 3][0]
        self.assertEqual(new["due"], hq.local_date())
        self.assertIn("relay to T5 not delivered", new["text"])
        code, out, _ = self.send(text="x", queue=True, terminal="term_9")  # no running task owns that pane
        self.assertEqual(code, 2)

    def test_a_refused_delivery_or_a_closed_task_falls_back_never_types_or_loses_it(self):
        self._state()
        _, out, _ = self.send(text="FYI one.", queue=True, followup=3)
        hq.thread_deliver(self.IDLE, lambda a: (2, {"refused": "policy: approve repo needs the owner"}))
        st = hq.load_state()
        self.assertEqual((st["thread_queue"][out["queued"]]["status"], st["followups"]["3"]["due"]),
                         ("fallback", hq.local_date()))
        self.send(text="FYI two.", queue=True)
        with hq.locked_state() as st:
            st["tasks"]["T5"]["status"] = "done"
        sent = []
        res = hq.thread_deliver(self.IDLE, lambda a: sent.append(a) or (0, {}))
        self.assertEqual((sent, res[0]["why"]), ([], "its task is no longer running"))

    def test_queue_text_passes_the_same_gates_as_a_direct_send(self):
        self._state()
        self.assertEqual(self.send(text="Owner rules: read-only.", queue=True)[0], 2)
        self.assertNotIn("thread_queue", hq.load_state())

    def test_queue_in_an_approve_repo_needs_user_asked_now_not_at_delivery(self):
        self._state()
        pol = {"repo": {"acme/app": {"autonomy": "approve"}}}
        with mock.patch.object(hq, "load_policy", return_value=pol):
            code, out, _ = self.send(text="FYI.", queue=True)
            self.assertEqual(code, 2)
            self.assertIn("approve", out["refused"])
            self.assertEqual(self.send(text="FYI.", queue=True, user_asked=True)[0], 0)


class SendAutoQueue(TempState):
    """A plain text prompt that `send` refuses only because the agent is busy (mid-turn, still rendering) is queued
    for the running task's next idle moment instead (one `send_auto_queue` row, no refusal row); nothing was typed.
    Digits, keys, slash/! commands, task briefs, --interrupt, --force and --no-auto keep the refusal; a pane no running
    task owns keeps it too. The queued text is HQ's message, never filed under the «reference» header."""

    MID = ("the agent is mid-turn: a restriction goes now as `--interrupt` then the text; reference info goes as "
           "`send --queue` (typed at its next idle moment); anything else waits for the turn to end")

    def _state(self, repo="acme/app"):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({
            "tasks": {"T5": {"id": "T5", "status": "running", "handle": "term_5", "repo": repo}}}))

    def args(self, **kw):
        return SimpleNamespace(**{**dict(terminal="term_5", text="Stop editing the API, keep the tests only.",
                                         enter=True, interrupt=False, reason="r", force=False, user_asked=False,
                                         for_kind=None, owner_quote=None, queue=False, followup=None, no_auto=False,
                                         json=True), **kw})

    def busy_do_send(self, refusal=None):
        refusal = refusal or self.MID

        def fake(a):
            if getattr(a, "auto_queue", False) and hq.SEND_AUTO_RE.search(refusal):
                return 2, {"ok": False, "refused": refusal, "escalate": False,
                           "_auto": {"action": "send", "terminal": a.terminal, "repo": "acme/app", "text": a.text,
                                     "refused": refusal}}
            return 2, {"ok": False, "refused": refusal, "escalate": False}
        return fake

    def send(self, refusal=None, **kw):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch.object(hq, "do_send", side_effect=self.busy_do_send(refusal)), \
                self.assertRaises(SystemExit) as e:
            hq.cmd_send(self.args(**kw))
        return e.exception.code, json.loads(buf.getvalue() or "{}")

    def actions(self):
        return [json.loads(l) for l in hq.ACTIONS_LOG.read_text().splitlines()] if hq.ACTIONS_LOG.exists() else []

    def test_a_busy_agent_gets_the_prompt_queued_not_refused(self):
        self._state()
        code, out = self.send()
        self.assertEqual(code, 0, out)
        self.assertTrue(out["queued"].startswith("relay:T5:"))  # «queued» here is a queue key, not delivered:queued
        self.assertNotIn("delivered", out)
        self.assertIn("queued instead of refused", out["auto"])
        q = hq.load_state()["thread_queue"][out["queued"]]
        self.assertEqual((q["status"], q["line"]), ("queued", "Stop editing the API, keep the tests only."))
        self.assertIn("mid-turn", q["auto"])
        rows = [r for r in self.actions() if r.get("action") in ("send", "send_auto_queue")]
        self.assertEqual([r["action"] for r in rows], ["send_auto_queue"])  # one row, no refusal row
        self.assertEqual(rows[0]["shape"], "agent mid-turn")
        self.assertEqual((hq.load_state().get("refusals") or {}), {})  # no refusal shape counted
        code, out2 = self.send(refusal="terminal printed 0.4s ago; it is still rendering")  # same text: one entry
        self.assertEqual((code, out2["queued"], out2.get("duplicate")), (0, out["queued"], True))

    def test_non_triggers_keep_the_refusal(self):
        self._state()
        for kw in ({"text": "1"}, {"text": "/compact"}, {"text": "!ls"}, {"text": "y"}, {"interrupt": True},
                   {"force": True}, {"no_auto": True}, {"enter": False},
                   {"text": "[from OpenHQ] Task T5: read /h/briefs/T5.md and do it."}):
            code, out = self.send(**kw)
            self.assertEqual(code, 2, kw)
            self.assertNotIn("queued", out, kw)
        for refusal in ("a dialog is open: send exactly one option key", "the agent's input line holds 'abc': the "
                        "user may be typing there", "no input line (❯/›/>) is visible on screen",
                        "ESCALATE: policy for acme/app is approve"):
            code, out = self.send(refusal=refusal)
            self.assertEqual(code, 2, refusal)
        self.assertFalse(hq.load_state().get("thread_queue"))

    def test_a_pane_no_running_task_owns_keeps_the_refusal_and_logs_it(self):
        self._state()
        code, out = self.send(terminal="term_9")
        self.assertEqual(code, 2)
        self.assertIn("mid-turn", out["refused"])
        self.assertIn("not queued: --queue: no running task owns term_9", out["auto_queue"])
        rows = [r for r in self.actions() if r.get("action") == "send"]
        self.assertEqual(len(rows), 1)
        self.assertIn("mid-turn", rows[0]["refused"])

    def test_a_dry_run_writes_no_queue_entry(self):
        self._state()
        with mock.patch.object(hq, "DRY_RUN", True):
            code, out = self.send()
        self.assertEqual((code, out.get("dry_run")), (0, True))
        self.assertIn("would_queue", out)
        self.assertFalse(hq.load_state().get("thread_queue"))

    def test_the_queued_message_is_worded_as_hq_s_message_and_reference_info_follows(self):
        self._state()
        self.send()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit):
            hq.cmd_send(self.args(text="FYI: staging is back.", queue=True))
        sent = []
        idle = {"attention": [], "workspaces": [{"agents": [{"handle": "term_5", "state": "done"}]}]}
        hq.thread_deliver(idle, lambda a: sent.append(a.text) or (0, {"ok": True}))
        self.assertEqual(len(sent), 1)
        head, _, tail = sent[0].partition("Also info for your task (reference")
        self.assertTrue(head.startswith("[from OpenHQ] Task T5: HQ's message, sent while you were mid-turn:"), sent)
        self.assertIn("Stop editing the API", head)
        self.assertIn("staging is back", tail)
        self.assertNotIn("Stop editing", tail)
        only_ref = hq.relay_text("T5", [{"line": "x"}])  # unchanged without an auto entry
        self.assertTrue(only_ref.startswith("[from OpenHQ] Task T5: info for your task (reference"))

    def test_an_auto_entry_that_falls_back_wakes_hq_as_an_instruction(self):
        self._state()
        _, out = self.send()
        with hq.locked_state() as st:
            st["thread_queue"][out["queued"]]["queued_ms"] -= (hq.THREAD_QUEUE_MAX_MIN + 1) * 60_000
        busy = {"attention": [], "workspaces": [{"agents": [{"handle": "term_5", "state": "working"}]}]}
        res = hq.thread_deliver(busy, lambda a: (0, {}))
        self.assertEqual(res[0]["status"], "fallback")
        f = next(iter(hq.load_state()["followups"].values()))
        self.assertEqual(f["due"], hq.local_date())
        self.assertIn("an instruction, auto-queued while the agent was busy", f["text"])
        self.assertIn("Stop editing the API", f["text"])

    def test_a_policy_refusal_is_not_queued(self):
        self._state()
        with mock.patch.object(hq, "policy_refusal", return_value="ESCALATE: policy for acme/app: approve"):
            code, out = self.send()
        self.assertEqual(code, 2)
        self.assertIn("not queued: ESCALATE", out["auto_queue"])
        self.assertFalse(hq.load_state().get("thread_queue"))

    def test_do_send_hands_a_busy_refusal_back_unlogged_only_when_asked(self):
        self._state()
        term = {"handle": "term_5", "lastOutputAt": 0}
        with mock.patch.object(hq, "locate", return_value=(term, {"repo": "acme/app"}, None)), \
                mock.patch.object(hq.LiveSource, "screen", return_value={"tail": [], "draft": None}), \
                mock.patch.object(hq, "preflight", return_value=self.MID), \
                mock.patch.object(hq, "fresh_session_refusal", return_value=None):
            code, p = hq.do_send(self.args(auto_queue=True))
            self.assertEqual((code, p["_auto"]["refused"]), (2, self.MID))
            self.assertFalse([r for r in self.actions() if r.get("action") == "send"])
            code, p = hq.do_send(self.args())
            self.assertNotIn("_auto", p)
            self.assertEqual(len([r for r in self.actions() if r.get("action") == "send"]), 1)

    def test_a_delivered_queued_send_is_relayed_and_never_queued_again(self):
        """Orca's «queued» receipt (typed, no turn start yet) differs from a queue key: the text was typed, so it
        counts as relayed and is never put in the send queue."""
        self._state()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), \
                mock.patch.object(hq, "do_send", return_value=(0, {"ok": False, "delivered": "queued"})), \
                self.assertRaises(SystemExit) as e:
            hq.cmd_send(self.args())
        out = json.loads(buf.getvalue())
        self.assertEqual((e.exception.code, out["delivered"]), (0, "queued"))
        self.assertNotIn("queued", out)  # no queue key
        self.assertFalse(hq.load_state().get("thread_queue"))
        self.assertIn("queued", hq.RELAYED)


class SendAutoDrop(TempState):
    """A direct `send` with Enter that delivered «yes» into a running task's pane drops that task's queued AUTO relays
    with the same text queued before the send began (status `dropped`, one `send_auto_drop` row, an open --followup
    closes). Kept: another text, another task, a reference relay, an entry queued after the send began, a claimed
    entry, and every send that did not deliver «yes» with Enter."""

    TEXT = "Stop editing the API, keep the tests only."

    def setUp(self):
        super().setUp()
        clock = mock.patch.dict(hq._clock, {"now": 1_795_000_000_000})  # own clock: unique keys, ordered times
        clock.start()
        self.addCleanup(clock.stop)
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with hq.locked_state() as st:
            st.clear()
            st.update({"tasks": {
                "T5": {"id": "T5", "status": "running", "handle": "term_5", "repo": "acme/app"},
                "T6": {"id": "T6", "status": "running", "handle": "term_6", "repo": "acme/app"}},
                "followups": {"7": {"id": 7, "status": "open", "due": "2026-01-28", "text": "relay"}}})

    def args(self, **kw):
        return SimpleNamespace(**{**dict(terminal="term_5", text=self.TEXT, enter=True, interrupt=False, reason="r",
                                         force=False, user_asked=False, for_kind=None, owner_quote=None, queue=False,
                                         followup=None, no_auto=False, json=True), **kw})

    def enqueue(self, terminal="term_5", text=None, auto="the agent is mid-turn", age_ms=60_000, followup=None):
        hq._clock["now"] += 1
        code, p = hq.send_queue(self.args(terminal=terminal, text=text or self.TEXT, followup=followup), auto=auto)
        self.assertEqual(code, 0, p)
        with hq.locked_state() as st:
            st["thread_queue"][p["queued"]]["queued_ms"] -= age_ms
        return p["queued"]

    def send(self, result=(0, {"ok": True, "delivered": "yes"}), side=None, **kw):
        def fake(a):
            hq._clock["now"] += 5  # the send takes time
            if side:
                side()
            return result[0], dict(result[1])  # a fresh payload per call: cmd_send adds keys to it
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch.object(hq, "do_send", side_effect=fake), \
                self.assertRaises(SystemExit) as e:
            hq.cmd_send(self.args(**kw))
        return e.exception.code, json.loads(buf.getvalue() or "{}")

    def status(self, key):
        return hq.load_state()["thread_queue"][key]["status"]

    def rows(self):
        return [json.loads(l) for l in hq.ACTIONS_LOG.read_text().splitlines()
                if '"send_auto_drop"' in l] if hq.ACTIONS_LOG.exists() else []

    def test_a_delivered_direct_send_drops_the_earlier_auto_relay_with_the_same_text(self):
        key = self.enqueue(text="  Stop editing the API,\n keep the tests only. ", followup=7)
        code, out = self.send(interrupt=True)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["dropped_queued"], [key])
        q = hq.load_state()["thread_queue"][key]
        self.assertEqual(q["status"], "dropped")
        self.assertIn("delivered directly", q["why"])
        self.assertEqual(hq.load_state()["followups"]["7"]["status"], "done")
        self.assertEqual([(r["task"], r["key"]) for r in self.rows()], [("T5", key)])
        sent = []  # the watcher never types it
        idle = {"attention": [], "workspaces": [{"agents": [{"handle": "term_5", "state": "done"}]}]}
        hq.thread_deliver(idle, lambda a: sent.append(a.text) or (0, {"ok": True}))
        self.assertEqual(sent, [])

    def test_keep_another_text_another_task_and_a_reference_relay(self):
        other_text = self.enqueue(text="Run the e2e suite too.")
        other_task = self.enqueue(terminal="term_6")
        reference = self.enqueue(auto=None)
        code, out = self.send()
        self.assertEqual(code, 0, out)
        self.assertNotIn("dropped_queued", out)
        for key in (other_text, other_task, reference):
            self.assertEqual(self.status(key), "queued", key)
        self.assertEqual(self.rows(), [])

    def test_keep_an_entry_queued_after_the_send_began(self):
        later = []
        code, out = self.send(text="continue", side=lambda: later.append(self.enqueue(text="continue", age_ms=0)))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.status(later[0]), "queued")
        self.assertNotIn("dropped_queued", out)

    def test_a_continue_delivered_first_and_auto_queued_later_is_still_typed(self):
        code, out = self.send(text="continue")  # nothing queued yet: nothing to drop
        self.assertEqual(code, 0, out)
        later = self.enqueue(text="continue", age_ms=0)  # the agent got busy; the next «continue» waits
        sent = []
        idle = {"attention": [], "workspaces": [{"agents": [{"handle": "term_5", "state": "done"}]}]}
        hq.thread_deliver(idle, lambda a: sent.append(a.text) or (0, {"ok": True}))
        self.assertEqual(len(sent), 1)
        self.assertIn("continue", sent[0])
        self.assertEqual(self.status(later), "delivered")

    def test_keep_on_every_send_that_did_not_deliver_yes_with_enter(self):
        key = self.enqueue()
        for result, kw in (((2, {"ok": False, "refused": "a dialog is open"}), {}),
                           ((1, {"ok": False, "delivered": "no", "detail": "typing failed"}), {}),
                           ((0, {"ok": True, "delivered": "unknown"}), {}),
                           ((0, {"ok": True, "delivered": "queued"}), {}),
                           ((0, {"ok": True, "dry_run": True}), {}),
                           ((0, {"ok": True, "delivered": "yes"}), {"enter": False})):
            self.send(result=result, **kw)
            self.assertEqual(self.status(key), "queued", (result, kw))
        self.assertEqual(self.rows(), [])

    def test_keep_a_claimed_entry(self):
        key = self.enqueue()
        with hq.locked_state() as st:
            st["thread_queue"][key]["claim"] = {"by": "watcher", "pid": 1, "ms": hq.now_ms()}
        self.send()
        self.assertEqual(self.status(key), "queued")

    def test_a_failing_drop_never_fails_the_delivered_send(self):
        key = self.enqueue()
        with mock.patch.object(hq, "send_auto_drop", side_effect=OSError("disk full")):
            code, out = self.send()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.status(key), "queued")
        self.assertIn("disk full", self.rows()[0]["error"])

    def test_the_relay_normaliser_is_shared(self):
        self.assertEqual(hq.relay_line(" a \n b\t c "), "a b c")
        self.assertEqual(hq.relay_line(None), "")


class RelayPass(TempState):
    """Queued relays claimed once, the per-pane typing lock, the watchdog's pass while HQ is busy."""

    def setUp(self):
        super().setUp()
        hq._clock["now"] = None  # queue() stamps real time: a fixture clock left by another test reads as 60 min old

    def queue(self, claim=None, handle="term_r"):
        q = {"task": "T5", "handle": handle, "kind": "relay", "line": "the base branch moved; rebase before merge",
             "queued_ms": hq.now_ms(), "status": "queued", "repo": "acme/app"}
        if claim:
            q["claim"] = claim
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T5": {"id": "T5", "status": "running", "handle": handle}},
                                             "thread_queue": {"relay:T5:1": q}}))

    ROWS = {"term_r": {"state": "done"}}

    def test_two_passes_never_type_one_entry(self):
        self.queue()
        typed = []

        def first(a):  # while the first pass types, a second pass (the watchdog) runs: it finds the claim
            typed.append(a.typer)
            self.assertEqual(hq.thread_deliver({}, sender=lambda b: self.fail("typed twice"), rows=self.ROWS,
                                               relays_only=True, who="watchdog"), [])
            return 0, {"ok": True, "delivered": "yes"}
        (res,) = hq.thread_deliver({}, sender=first, rows=self.ROWS)
        self.assertEqual((res["status"], typed), ("delivered", ["watcher"]))
        q = hq.load_state()["thread_queue"]["relay:T5:1"]
        self.assertNotIn("claim", q)

    def test_a_stale_claim_falls_back_and_is_never_typed_again(self):
        self.queue(claim={"by": "watchdog", "pid": 999999, "ms": hq.now_ms() - (hq.THREAD_CLAIM_STALE_S + 5) * 1000})
        self.assertEqual(hq.thread_deliver({}, sender=lambda a: self.fail("retyped"), rows=self.ROWS), [])
        q = hq.load_state()["thread_queue"]["relay:T5:1"]
        self.assertNotEqual(q["status"], "queued")
        self.assertNotIn("claim", q)

    def test_a_pane_another_process_types_into_is_refused_as_busy(self):
        args = SimpleNamespace(terminal="term_r", text="go on", enter=True, interrupt=False, force=False,
                               user_asked=False, reason="t", confirm_s=0)
        live = mock.MagicMock()
        live.return_value.screen.return_value = {"tail": [], "draft": None}
        with mock.patch.object(hq, "locate", return_value=({"handle": "term_r"}, {"repo": "r"}, None)), \
                mock.patch.object(hq, "LiveSource", live), mock.patch.object(hq, "policy_for", return_value={}), \
                mock.patch.object(hq, "preflight", return_value=None), \
                mock.patch.object(hq, "fresh_session_refusal", return_value=None), \
                mock.patch.object(hq, "_deliver", return_value=(0, {"ok": True, "delivered": "yes"})) as dl:
            hq.STATE_FILE.write_text(json.dumps({"typing": {"term_r": {"by": "watchdog", "pid": os.getppid(),
                                                                       "ms": hq.now_ms()}}}))
            code, payload = hq.do_send(args)
            self.assertEqual(code, 2)
            self.assertTrue(hq.THREAD_BUSY_RE.search(payload["refused"]))  # the relay stays queued, no fallback
            self.assertFalse(dl.called)
            hq.STATE_FILE.write_text(json.dumps({"typing": {"term_r": {"by": "watchdog", "pid": 999999,
                                                                       "ms": hq.now_ms()}}}))  # a dead pid
            code, _ = hq.do_send(args)
            self.assertEqual(code, 0)
        self.assertEqual(hq.load_state().get("typing"), {})  # released after the send

    def test_watchdog_pass_runs_only_while_hq_is_busy_and_the_watcher_is_away(self):
        self.queue()
        agent = {"paneKey": "p1", "state": "done", "mainAgent": {"state": "done"}}  # a raw row: no handle key
        found = lambda h: ({"handle": h}, {}, agent) if h == "term_r" else (None, None, None)
        now = hq.now_ms()
        st = hq.load_state()
        st["watch"] = {"last_poll_ms": now - 30_000, "watcher": {"pid": os.getpid()}}  # a live watcher polls
        self.assertIsNone(hq.watchdog_relay_pass(st, {"active": True}, now, sender=lambda a: self.fail("w"),
                                                 locator=found))
        st["watch"] = {"last_poll_ms": now - 30_000, "watcher": {"pid": 999999}}  # it woke HQ and exited
        self.assertIsNone(hq.watchdog_relay_pass(st, {"active": False}, now, sender=lambda a: self.fail("i"),
                                                 locator=found))
        with mock.patch.object(hq, "WATCHDOG_RELAY_PASS", False):
            self.assertIsNone(hq.watchdog_relay_pass(st, {"active": True}, now, locator=found))
        sent = []
        (res,) = hq.watchdog_relay_pass(st, {"active": True}, now, locator=found,
                                        sender=lambda a: (sent.append(a), (0, {"ok": True}))[1])
        self.assertEqual((res["status"], sent[0].typer, sent[0].terminal), ("delivered", "watchdog", "term_r"))
        self.queue()
        busy = dict(agent, state="working", mainAgent={"state": "working"})
        self.assertEqual(hq.watchdog_relay_pass(hq.load_state() | {"watch": {"last_poll_ms": 0}}, {"active": True},
                                                now, sender=lambda a: self.fail("mid-turn"),
                                                locator=lambda h: ({"handle": h}, {}, busy)), [])
        self.assertEqual(hq.load_state()["thread_queue"]["relay:T5:1"]["status"], "queued")

    def test_an_orca_error_before_typing_leaves_the_entry_queued_and_unclaimed(self):
        self.queue()

        def boom(a):
            raise RuntimeError("orca terminal read: timeout")
        with self.assertRaises(RuntimeError):
            hq.thread_deliver({}, sender=boom, rows=self.ROWS)
        q = hq.load_state()["thread_queue"]["relay:T5:1"]
        self.assertEqual(q["status"], "queued")
        self.assertNotIn("claim", q)  # the next poll types it; no «delivery unknown» fallback

    def test_a_retry_after_a_false_not_delivered_presses_enter_only(self):
        self.queue()
        text = hq.relay_text("T5", [hq.load_state()["thread_queue"]["relay:T5:1"]])
        words, lines, cur = text.split()[-14:], [], ""
        for w in words:  # the box shows the text's last words, wrapped, under the «↑ N more» row
            if len(cur) + len(w) > 50:
                lines.append("  " + cur.strip())
                cur = ""
            cur += " " + w
        lines.append("  " + cur.strip())
        tail = ["✻ done", "────────── ↑ 3 more ───"] + lines + [RULE80, "  ⏵⏵ auto mode on"]
        ran = []
        live = mock.MagicMock()
        live.return_value.screen.return_value = {"tail": tail, "draft": None}
        hq._clock["now"] = None
        with mock.patch.object(hq, "locate", return_value=(dict(TERM, handle="term_r"), {"repo": "acme/app"},
                                                             DONE)), \
                mock.patch.object(hq, "LiveSource", live), \
                mock.patch.object(hq, "policy_for", return_value={"autonomy": "full", "escalate": None}), \
                mock.patch.object(hq, "fresh_session_refusal", return_value=None), \
                mock.patch.object(hq, "run", lambda cmd, timeout=0: (ran.append(cmd), (0, "{}", ""))[1]):
            (res,) = hq.thread_deliver({}, rows=self.ROWS)
        self.assertEqual(res["status"], "delivered", res)
        (cmd,) = ran


class QuietStartRetry(TempState):
    """start's first send retries a still-rendering or mid-turn pane; each retried try writes a quiet `send_retry`
    row, only the try that ends the loop writes a `send` refusal row, so send-refusal counts mean HQ-visible refusals.
    Runs the real do_send."""

    RENDER = "terminal printed 1.2s ago; it is still rendering"

    def actions(self):
        return [json.loads(l) for l in hq.ACTIONS_LOG.read_text().splitlines()] if hq.ACTIONS_LOG.exists() else []

    def run_start(self, refusals, final=(0, {"ok": True, "delivered": "yes"})):
        """`refusals`: preflight's answer per try (None = passes); after the list runs out every try passes. The
        clock moves only with the loop's sleeps."""
        seq, sleeps = list(refusals), []
        clock = lambda: sum(sleeps)  # noqa: E731
        term = {"handle": "term_new", "lastOutputAt": 0, "agentIdentity": "claude"}
        with mock.patch.object(hq, "locate", return_value=(term, {"repo": "acme/app", "displayName": "w"}, None)), \
                mock.patch.object(hq.LiveSource, "screen", return_value={"tail": [], "draft": None}), \
                mock.patch.object(hq, "preflight", side_effect=lambda *a, **k: seq.pop(0) if seq else None), \
                mock.patch.object(hq, "fresh_session_refusal", return_value=None), \
                mock.patch.object(hq, "typing_acquire", return_value=None), \
                mock.patch.object(hq, "typing_release"), \
                mock.patch.object(hq, "_do_send_typed", return_value=final):
            return hq.start_send_pointer("term_new", "[from OpenHQ] Task T9: read x and do it.", "T9",
                                         sleep=sleeps.append, clock=clock)

    def test_n_rendering_retries_then_success_write_no_refusal_row(self):
        code, payload = self.run_start([self.RENDER] * 5)
        self.assertEqual((code, payload["tries"]), (0, 6), payload)
        self.assertNotIn("_retry", payload)
        rows = self.actions()
        self.assertFalse([r for r in rows if r.get("action") == "send" and r.get("refused")], rows)
        quiet = [r for r in rows if r.get("action") == "send_retry"]
        self.assertEqual([r["try"] for r in quiet], [1, 2, 3, 4, 5])
        self.assertEqual({(r["task"], r["terminal"]) for r in quiet}, {("T9", "term_new")})
        self.assertNotIn("screen_before", quiet[0])  # small: no screen copy per retry
        self.assertFalse(hq.load_state().get("refusals"))  # no refusal shape either

    def test_a_retry_that_runs_out_of_tries_writes_one_send_refusal_row(self):
        code, payload = self.run_start([self.RENDER] * 200)  # load unknown: the 90 s budget, a try every 4 s
        budget = hq.START_AGENT_WAIT_UNKNOWN_S
        self.assertEqual((code, payload["tries"], payload["wait_budget_s"]),
                         (2, budget // hq.START_SEND_POLL_S + 1 + (budget % hq.START_SEND_POLL_S > 0), budget))
        self.assertNotIn("_retry", payload)
        rows = self.actions()
        refused = [r for r in rows if r.get("action") == "send" and r.get("refused")]
        self.assertEqual(len(refused), 1, refused)
        self.assertEqual(refused[0]["tries"], payload["tries"])
        self.assertIn("screen_before", refused[0])  # the real row keeps its full shape
        self.assertEqual(len([r for r in rows if r.get("action") == "send_retry"]), payload["tries"] - 1)

    def test_a_refusal_start_does_not_retry_still_writes_its_send_row(self):
        typing = "the agent's input line holds 'abc': the user may be typing there"
        code, payload = self.run_start([self.RENDER, typing])
        self.assertEqual((code, payload["tries"]), (2, 2))
        rows = self.actions()
        refused = [r for r in rows if r.get("action") == "send" and r.get("refused")]
        self.assertEqual([r["refused"] for r in refused], [typing])
        self.assertEqual(len([r for r in rows if r.get("action") == "send_retry"]), 1)

    def test_a_plain_send_without_the_flag_logs_its_rendering_refusal_as_before(self):
        term = {"handle": "term_5", "lastOutputAt": 0}
        with mock.patch.object(hq, "locate", return_value=(term, {"repo": "acme/app"}, None)), \
                mock.patch.object(hq.LiveSource, "screen", return_value={"tail": [], "draft": None}), \
                mock.patch.object(hq, "preflight", return_value=self.RENDER), \
                mock.patch.object(hq, "fresh_session_refusal", return_value=None):
            code, p = hq.do_send(SimpleNamespace(terminal="term_5", text="hi", enter=True, interrupt=False,
                                                 force=False, user_asked=False, reason="r", no_render_retry=True))
        self.assertEqual(code, 2)
        self.assertNotIn("_retry", p)
        self.assertEqual(len([r for r in self.actions() if r.get("action") == "send" and r.get("refused")]), 1)


class SendBusyRetry(TempState):
    """`hq.py send` waits for a still-printing pane inside send, bounded by SEND_BUSY_RETRY_TRIES and
    SEND_BUSY_RETRY_MAX_S, before typing anything and without any lock; other callers keep one retry; mid-turn is not
    waited for; after the limit the refusal is logged and returned as before."""
    R = "terminal printed 0.5s ago; it is still rendering"

    def send(self, refusals, **kw):
        args = SimpleNamespace(terminal="term_x", text="go on", enter=True, interrupt=False, force=False,
                               user_asked=False, reason="t", confirm_s=0, **kw)
        live = mock.MagicMock()
        live.return_value.screen.return_value = {"tail": [], "draft": None}
        sleeps, typed, locks = [], [], []

        def fake_typed(a, entry, screen, agent, retried, rt):
            typed.append(a.text)
            return 0, {"ok": True, "delivered": "yes", **rt}
        with mock.patch.object(hq, "locate", return_value=({"handle": "term_x"}, {"repo": "acme/app"}, None)), \
                mock.patch.object(hq, "LiveSource", live), mock.patch.object(hq, "policy_for", return_value={}), \
                mock.patch.object(hq, "preflight", side_effect=refusals) as pf, \
                mock.patch.object(hq, "fresh_session_refusal", return_value=None), \
                mock.patch.object(hq, "typing_acquire", side_effect=lambda *a: locks.append(len(sleeps))), \
                mock.patch.object(hq, "typing_release", return_value=None), \
                mock.patch.object(hq, "_do_send_typed", side_effect=fake_typed), \
                mock.patch.object(hq.time, "sleep", sleeps.append):
            code, payload = hq.do_send(args)
        return code, payload, pf.call_count, sleeps, typed, locks

    def busy(self):
        return dict(render_retry_tries=hq.SEND_BUSY_RETRY_TRIES, render_retry_max_s=hq.SEND_BUSY_RETRY_MAX_S)

    def test_send_waits_bounded_then_types_exactly_once_after_the_wait_and_no_lock_while_waiting(self):
        code, payload, calls, sleeps, typed, locks = self.send([self.R, self.R, None], **self.busy())
        self.assertEqual((code, calls, sleeps, typed), (0, 3, [5, 5], ["go on"]))
        self.assertEqual(locks, [2])  # the typing lock is taken once, after both waits
        self.assertEqual((payload["retried"], payload["render_tries"]), (True, 2))

    def test_after_the_limit_the_refusal_is_logged_and_returned_as_before(self):
        code, payload, calls, sleeps, typed, _ = self.send([self.R] * 10, **self.busy())
        self.assertEqual((code, typed), (2, []))
        self.assertEqual(len(sleeps), hq.SEND_BUSY_RETRY_TRIES)
        self.assertLessEqual(sum(sleeps), hq.SEND_BUSY_RETRY_MAX_S)
        self.assertEqual(calls, hq.SEND_BUSY_RETRY_TRIES + 1)
        self.assertEqual(payload["shape"], "pane still rendering")
        rows = [json.loads(l) for l in (self.tmp / "actions.log").read_text().splitlines() if l.strip()]
        self.assertEqual(len([r for r in rows if r.get("action") == "send" and r.get("refused")]), 1)

    def test_other_callers_keep_one_retry_and_mid_turn_is_not_waited_for(self):
        code, _, calls, sleeps, typed, _ = self.send([self.R] * 3)  # no opt-in: the watcher's callers, start, …
        self.assertEqual((code, calls, sleeps, typed), (2, 2, [hq.SEND_RENDER_RETRY_S], []))
        code, _, calls, sleeps, _, _ = self.send(["the agent is mid-turn; wait for it"], **self.busy())
        self.assertEqual((code, calls, sleeps), (2, 1, []))
        code, _, calls, sleeps, _, _ = self.send([self.R], no_render_retry=True, **self.busy())
        self.assertEqual((code, calls, sleeps), (2, 1, []))

    def test_cmd_send_opts_in(self):
        seen = {}

        def fake(args):
            seen.update(tries=args.render_retry_tries, max_s=args.render_retry_max_s)
            return 0, {"ok": True, "delivered": "yes"}
        with mock.patch.object(hq, "do_send", side_effect=fake), \
                mock.patch.object(hq, "send_auto_drop", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            hq.cmd_send(send_args(text="go on", enter=True, reason="t"))
        self.assertEqual(seen, {"tries": hq.SEND_BUSY_RETRY_TRIES, "max_s": hq.SEND_BUSY_RETRY_MAX_S})


class PeekStatusTrim(unittest.TestCase):
    """peek drops the status-bar lines under Claude's input box that repeat the header or carry nothing HQ acts on;
    the Context/Usage line loses its glyphs; the mode line and the agent's own lines stay."""

    def test_peek_drops_the_status_bar_and_keeps_every_screen_and_mode_line(self):
        tail = ["  (exit 0) landed with tests, suites green /h/reports/T7.md",
                "✻ Crunched for 10m 0s · done 7:44 AM", "─" * 40, "❯", "─" * 40,
                "  [Model 1.0] │ fix-login git:(fix-login) ⎇ fix-login",
                "  Context ██░░░░░░░░ 19% │ Usage ████░░░░░░ 42% ▲ (resets in 2h 46m) | Weekly ████████░░ 76% ▲ (resets in 3d 21h)",
                "  Cache hit 98.5%",
                "  ⏵⏵ bypass permissions on (shift+tab to cycle) · 1 shell · ↓ to manage"]
        got = hq.peek_status_trim(hq.peek_lines(tail, 40))
        self.assertEqual(got, [
            "  (exit 0) landed with tests, suites green /h/reports/T7.md",
            "✻ Crunched for 10m 0s · done 7:44 AM", "❯",
            "  Context 19% │ Usage 42% ▲ (resets in 2h 46m) | Weekly 76% ▲ (resets in 3d 21h)",
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · 1 shell · ↓ to manage"])
        before, after = sum(map(len, hq.peek_lines(tail, 40))), sum(map(len, got))
        self.assertLess(after, before * 0.75)
        plain = ["⏺ Running the suite", "  Ran 3 shell commands", "❯ ", "  ? for shortcuts", "  [x] done │ ok"]
        self.assertEqual(hq.peek_status_trim(hq.peek_lines(plain, 40)), hq.peek_lines(plain, 40))  # nothing to cut
        above = ["[1] │ an agent's own table row", "Cache hit ratio is 98%", "❯ ", "  [Model 1.0] │ main"]
        self.assertEqual(hq.peek_status_trim(above), above[:3])  # above the box nothing is cut
        self.assertEqual(hq.peek_status_trim(above[:2]), above[:2])  # no box on screen: nothing is cut


class RelayEntriesInOldReaders(TempState):
    """Relay entries (kind relay, a claim, the `dropped` status) sit in the same thread_queue as thread subscriptions:
    the snapshot, thread_merge and `hq.py thread` list read them without error and never retype or reopen them."""

    def seed(self):
        now = NOW
        rel = {"task": "T5", "handle": "term_5", "kind": "relay", "line": "FYI", "repo": "acme/app"}
        return {"relay:T5:1": {**rel, "status": "queued", "queued_ms": now - 60_000,
                               "claim": {"by": "watcher", "pid": 1, "ms": now}},
                "relay:T5:2": {**rel, "status": "delivered", "queued_ms": now - 60_000, "done_ms": now},
                "relay:T5:3": {**rel, "status": "fallback", "queued_ms": now - 60_000, "done_ms": now, "why": "x"},
                "relay:T5:4": {**rel, "status": "dropped", "queued_ms": now - 60_000, "done_ms": now, "why": "y",
                               "auto": "the agent is mid-turn"}}

    def test_snapshot_merge_and_thread_list_tolerate_relay_entries(self):
        tq = self.seed()
        state = {"tasks": {"T5": {"id": "T5", "status": "running", "handle": "term_5", "repo": "acme/app"}},
                 "thread_queue": json.loads(json.dumps(tq)), "typing": {"term_5": {"by": "x", "pid": 1, "ms": NOW}}}
        snapshot(state=state)
        self.assertEqual(state["thread_queue"], tq)  # untouched, the claim kept
        self.assertIn("typing", state)
        hq.thread_merge(state, {"relay:T5:4": {"status": "queued"}}, {}, NOW)
        self.assertEqual(state["thread_queue"]["relay:T5:4"]["status"], "dropped")  # final, never reopened
        hq.thread_merge(state, {}, {}, NOW + (hq.THREAD_QUEUE_KEEP_D + 1) * 86_400_000)
        self.assertEqual(state["thread_queue"], {})  # pruned by age like every other entry
        hq.STATE_FILE.write_text(json.dumps({**state, "thread_queue": tq}))
        hq._clock["now"] = NOW
        listed = io_capture(lambda: hq.cmd_thread(SimpleNamespace(op="list", all=True, json=False)))
        self.assertEqual(listed.count("· relay ·"), 4, listed)

    def test_a_healthy_watchdog_tick_runs_the_relay_pass_and_a_dry_run_does_not(self):
        src = SimpleNamespace(terminals=lambda: [{"handle": "term_hq", "connected": True, "writable": True}],
                              worktrees=lambda: [])
        healthy = {"watch": {"watchdog": {"first_ms": NOW - 60_000, "last_ms": NOW - 60_000}},
                   "hq_context": {"ms": NOW - 60_000, "handle": "term_hq"}}
        for dry, want in ((False, [1]), (True, [])):
            hq.STATE_FILE.write_text(json.dumps(healthy))
            hq._clock["now"] = NOW
            calls = []
            with mock.patch.object(hq, "locate", lambda h: (None, None, None)), \
                    mock.patch.object(hq, "stray_watchers", lambda keep: []), mock.patch.object(hq, "log_action"), \
                    mock.patch.object(hq, "watchdog_relay_pass", lambda *a, **k: calls.append(1) or []), \
                    mock.patch("sys.stdout", io.StringIO()) as out:
                try:
                    hq.cmd_watchdog(SimpleNamespace(dry_run=dry), src=src, alive=lambda pid: True,
                                    kill=lambda pid, sig: self.fail("nothing to kill"), send=lambda a: (1, {}))
                except SystemExit:
                    pass
            self.assertTrue(json.loads(out.getvalue())["ok"], dry)
            self.assertEqual(calls, want, dry)


class StartDuplicate(StartBase):
    """A hand start whose title and repo match a running or reported task from under 10 min ago is refused (two
    agents on one task); --force passes; a failed or closed twin, or a forced start, only warns."""

    def go(self, twin=None, **kw):
        hq._clock["now"] = NOW
        self.addCleanup(hq._clock.update, {"now": None})
        tasks = {"T1": {"id": "T1", "title": "HAR check", "repo": self.wt["repo"], "created_ms": NOW - 60_000,
                        "status": "running", **(twin or {})}}
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": 1, "tasks": tasks}))
        buf = io.StringIO()
        code = None
        with contextlib.redirect_stdout(buf):
            try:
                self.start(capture=False, **kw)
            except SystemExit as e:
                code = e.code
        return code, json.loads(buf.getvalue().strip().splitlines()[0] if code == 2 else buf.getvalue())

    def test_a_live_twin_refuses_and_writes_no_task(self):
        for status in ("running", "reported"):
            code, out = self.go({"status": status})
            self.assertEqual(code, 2, out)
            self.assertIn("duplicate start: T1", out["refused"])
            self.assertIn("--force", out["refused"])
            self.assertEqual(list(json.loads(hq.STATE_FILE.read_text())["tasks"]), ["T1"])

    def test_force_passes_and_warns(self):
        code, out = self.go(force=True)
        self.assertIsNone(code, out)
        self.assertTrue(out["ok"], out)
        self.assertIn("duplicate start? T1", out["warnings"][0])

    def test_a_failed_twin_warns_an_old_or_other_repo_twin_is_silent(self):
        code, out = self.go({"status": "launch_failed"})
        self.assertIsNone(code, out)
        self.assertIn("duplicate start? T1", out["warnings"][0])
        for twin in ({"created_ms": NOW - 11 * 60_000}, {"repo": "other/repo"}, {"title": "Another task"}):
            code, out = self.go(twin)
            self.assertIsNone(code, (twin, out))
            self.assertNotIn("warnings", out, twin)

    def test_under_the_lock_a_twin_that_started_meanwhile_refuses(self):
        real = hq.start_dup_task
        calls = []

        def first_pass_misses(state, *a):  # the twin lands between the early read and the record lock
            calls.append(1)
            return None if len(calls) == 1 else real(state, *a)
        with mock.patch.object(hq, "start_dup_task", first_pass_misses):
            code, out = self.go()
        self.assertEqual((code, len(calls)), (2, 2), out)
        self.assertIn("duplicate start: T1", out["refused"])


class StartRepoName(TempState):
    """`start --repo-id <name>` (or `--repo <name>`, argparse's prefix of it) resolves the repo name to its Orca repo
    id: a live worktree of that repo first, then `orca repo list`; Orca down keeps the value; no match refuses."""

    REPOS = {"repos": [{"id": "rid-api", "displayName": "api", "path": "/h/src/api"},
                       {"id": "rid-web", "displayName": "web", "path": "/h/src/web"}]}

    def resolve(self, raw, wts=(), repos=None):
        repos = self.REPOS if repos is None else repos
        oj = mock.Mock(side_effect=repos) if isinstance(repos, Exception) else mock.Mock(return_value=repos)
        with mock.patch.object(hq, "orca_json", oj), \
                mock.patch.object(hq, "orca_repo_list", StartRepoName.real_list):
            return hq.start_repo_resolve(raw, list(wts))

    real_list = staticmethod(hq.orca_repo_list)

    def test_id_or_name_resolves(self):
        wts = [{"repoId": "rid-app", "repo": "app", "worktreeId": "w1"}]
        self.assertEqual(self.resolve("rid-app", wts), ("rid-app", "app", None))  # an id stays
        self.assertEqual(self.resolve("app", wts), ("rid-app", "app", None))  # a name: its live worktree
        self.assertEqual(self.resolve("api", wts), ("rid-api", "api", None))  # no worktree: orca repo list
        self.assertEqual(self.resolve("rid-web", wts), ("rid-web", "web", None))
        self.assertEqual(self.resolve("API")[0], "rid-api")  # case does not matter

    def test_unknown_name_refuses_orca_down_keeps_the_value(self):
        rid, repo, bad = self.resolve("nope")
        self.assertIsNone(repo)
        self.assertIn("neither an Orca repo id nor a repo name", bad)
        self.assertIn("api, web", bad)
        self.assertEqual(self.resolve("x", repos=RuntimeError("orca down")), ("x", None, None))
        self.assertEqual(self.resolve("x", repos={"repos": []}), ("x", None, None))  # an empty answer proves nothing

    def test_cli_repo_flag_reaches_the_create_as_the_repo_id(self):
        seen = {}
        with mock.patch.object(sys, "argv", ["hq.py", "start", "--repo", "api", "--name", "fix-1", "--shape", "scout",
                                             "--title", "x", "--task", "t", "--done", "d", "--user-asked"]), \
                mock.patch.object(hq, "DRY_RUN", True), mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "orca_repo_list", return_value=self.REPOS["repos"]), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture({**FIXTURE, "worktrees": []})):
            hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            hq.STATE_FILE.write_text(json.dumps({"baseline_ms": 1}))
            seen = json.loads(io_capture(hq.main))
        create = seen["would_run"][0]
        self.assertEqual(create[create.index("--repo") + 1], "id:rid-api")
        with mock.patch.object(sys, "argv", ["hq.py", "start", "--repo", "nope", "--name", "fix-1", "--shape",
                                             "scout", "--title", "x", "--task", "t", "--done", "d", "--user-asked"]), \
                mock.patch.object(hq, "orca_repo_list", return_value=self.REPOS["repos"]), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture({**FIXTURE, "worktrees": []})), \
                self.assertRaises(SystemExit) as e:
            hq.main()
        self.assertIn("neither an Orca repo id nor a repo name", str(e.exception.code))


class UntoldYesterday(TempState):
    """Recall lists yesterday's results that no reply named (closed or acked by hand), once, for the morning."""

    def test_only_yesterdays_unnamed_results_are_listed(self):
        import datetime as dt_
        today = dt_.datetime(2026, 3, 4, 9, 0)
        now = int(today.timestamp() * 1000)
        y = int(dt_.datetime(2026, 3, 3, 15, 0).timestamp() * 1000)
        tasks = {"T1": {"id": "T1", "title": "Fix login", "status": "done", "result_ms": y,
                        "result": "HQ-RESULT: done — fixed"},
                 "T2": {"id": "T2", "title": "Named", "status": "done", "result_ms": y, "named_ms": y + 1},
                 "T3": {"id": "T3", "title": "Today", "status": "done", "result_ms": now - 1000},
                 "T4": {"id": "T4", "title": "Still running", "status": "running", "result_ms": y},
                 "T5": {"id": "T5", "title": "Before the gate", "status": "done", "result_ms": y - 86_400_000}}
        state = {"tasks": tasks, "result_gate_since_ms": y - 3_600_000}
        lines = hq.untold_yesterday_lines(state, now)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("**T1** · Fix login: done — fixed", lines[0])
        self.assertEqual(hq.untold_yesterday_lines({"tasks": tasks}, now), [])  # no gate start: nothing
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps(state))
        with mock.patch.object(hq, "now_ms", return_value=now), mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": ""}):
            out = io_capture(lambda: hq.cmd_recall(SimpleNamespace()))
        self.assertIn("## Results from yesterday no reply named (1)", out)


# ---------------------------------------------------------------- start waits for a slow agent; the watcher repair

SCREEN_SHELL_ECHO = [  # tui-idle fired on the shell going idle after it echoed the agent command
    '➜  fresh git:(fresh) claude --settings /h/state/mcp/guard.json']
SCREEN_CLAUDE_NO_VERSION = [  # Claude drawn, Orca has not published the agent row yet
    '▝▜██████▀  Opus 4 with high effort · Claude Max',
    ' ▝▝   ▝▝   ~/w/fresh',
    "─" * 80,
    '❯\xa0Try "write a test for <filepath>"',
    "─" * 80,
    '  ⏵⏵ accept edits on (shift+tab to cycle)']
SCREEN_IDLE_CLAUDE = [
    ' ▐▛███▛█   Claude Code v2.1.0',
    '▝▜██████▀  Opus 4 with high effort · Claude Max',
    ' ▝▝   ▝▝   ~/w/fresh',
    "─" * 80,
    '❯\xa0Try "how does <filepath> work?"',
    "─" * 80,
    '  ⏵⏵ accept edits on (shift+tab to cycle)']
SCREEN_OLD_CLAUDE_THEN_SHELL = SCREEN_IDLE_CLAUDE + ["", "➜  fresh git:(fresh) "]
SCREEN_TRUST = SCREEN_IDLE_CLAUDE[:3] + [
    " Do you trust the files in this folder?", " ❯ 1. Yes, proceed", "   2. No, exit", "",
    " Enter to confirm · Esc to cancel"]
SCREEN_PERMISSION = SCREEN_IDLE_CLAUDE[:3] + [
    " Bash command", "   rm -rf build", " Do you want to proceed?", " ❯ 1. Yes", "   2. No",
    " Esc to cancel · Tab to amend"]
SCREEN_BUSY = SCREEN_IDLE_CLAUDE[:3] + ["✻ Pondering… (25s · ↓ 621 tokens · esc to interrupt)"] + SCREEN_IDLE_CLAUDE[3:]
SCREEN_TYPED = [l if not l.startswith("❯") else "❯ someone is typing here" for l in SCREEN_IDLE_CLAUDE]
NO_AGENT = "no agent is known to run in this pane (it may be a plain shell); report it to the user"


class FakeClock:
    """time.monotonic + time.sleep for a polling loop: sleep advances the clock."""

    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


class StartWaitsForAgent(TempState):
    """tui-idle can fire on the shell (or before Orca publishes the agent row): the first «no agent is known» refusal
    must not end the start; it polls to a deadline that grows with the load."""

    def test_the_screen_recogniser_takes_only_an_idle_claude_prompt(self):
        self.assertTrue(hq.claude_idle_screen(SCREEN_CLAUDE_NO_VERSION))
        self.assertTrue(hq.claude_idle_screen(SCREEN_IDLE_CLAUDE))
        for name, tail in (("shell, command echoed", SCREEN_SHELL_ECHO),
                           ("old Claude screen above a shell prompt", SCREEN_OLD_CLAUDE_THEN_SHELL),
                           ("trust dialog", SCREEN_TRUST), ("permission dialog", SCREEN_PERMISSION),
                           ("busy", SCREEN_BUSY), ("text in the input line", SCREEN_TYPED), ("empty", [])):
            self.assertFalse(hq.claude_idle_screen(tail), name)

    def test_the_deadline_grows_with_load_and_has_a_hard_cap(self):
        self.assertEqual([hq.start_agent_wait_s(x) for x in (0, 14.0, 31.2, 51.1, 400, None)],
                         [60, 88, 122, 150, 150, hq.START_AGENT_WAIT_UNKNOWN_S])

    def test_preflight_takes_the_pane_screen_for_the_agent_only_when_start_asks(self):
        hq._clock["now"] = NOW
        self.addCleanup(hq._clock.update, {"now": None})
        term = {**TERM, "agentIdentity": None}
        start = send_args(text="[from OpenHQ] Task T9: read it", enter=True, user_asked=True, screen_agent=True)
        self.assertIsNone(hq.preflight(start, term, None, {"tail": SCREEN_CLAUDE_NO_VERSION, "draft": None}))
        self.assertIn("no agent is known", hq.preflight(start, term, None, {"tail": SCREEN_SHELL_ECHO, "draft": None}))
        plain = send_args(text="[from OpenHQ] Task T9: read it", enter=True, user_asked=True)
        self.assertIn("no agent is known", hq.preflight(plain, term, None, {"tail": SCREEN_CLAUDE_NO_VERSION,
                                                                            "draft": None}))
        self.assertIn("no agent is known", hq.preflight(start, term, None, {"tail": SCREEN_TRUST, "draft": None}))

    def test_a_slow_agent_that_appears_after_40_s_gets_the_brief(self):
        clock, calls = FakeClock(), []

        def sender(a):
            calls.append(a)
            self.assertTrue(a.screen_agent and a.quiet_refusal and a.user_asked)
            return (0, {"ok": True, "delivered": "yes"}) if clock.t >= 40 else (2, {"ok": False, "refused": NO_AGENT})
        code, payload = hq.start_send_pointer("term_new", "[from OpenHQ] Task T9: read x and do it.", "T9",
                                              load1=14.0, sender=sender, clock=clock, sleep=clock.sleep)
        self.assertEqual(code, 0, payload)
        self.assertEqual(len(calls), 11)  # 0, 4, …, 40 s
        self.assertEqual((payload["tries"], payload["waited_s"], payload["wait_budget_s"]), (11, 40, 88))

    def test_no_agent_at_all_fails_in_bounded_time(self):
        for load in (None, 14.0, 51.1, 999):
            clock, calls = FakeClock(), []
            code, payload = hq.start_send_pointer(
                "term_new", "p", "T9", load1=load, sender=lambda a: calls.append(a) or (2, {"refused": NO_AGENT}),
                clock=clock, sleep=clock.sleep)
            budget = hq.start_agent_wait_s(load)
            self.assertEqual(code, 2)
            self.assertIn("no agent is known", payload["refused"])
            self.assertLessEqual(clock.t, budget + hq.START_SEND_POLL_S, load)
            self.assertLessEqual(clock.t, hq.START_AGENT_WAIT_CAP_S + hq.START_SEND_POLL_S)
            self.assertEqual(len(calls), len(clock.sleeps) + 1)

    def test_max_s_shrinks_the_budget_to_what_is_left_of_the_start(self):
        clock = FakeClock()
        code, payload = hq.start_send_pointer("h", "p", "T9", load1=51.1, sender=lambda a: (2, {"refused": NO_AGENT}),
                                              clock=clock, sleep=clock.sleep, max_s=20)
        self.assertEqual((code, payload["wait_budget_s"]), (2, 20))
        self.assertLessEqual(clock.t, 20 + hq.START_SEND_POLL_S)

    def test_other_refusals_and_failed_deliveries_end_the_wait_at_once(self):
        for result in ((2, {"refused": "the agent's input line holds 'x': the user may be typing there"}),
                       (1, {"delivered": "no", "detail": "typing failed"}), (0, {"ok": True})):
            clock, calls = FakeClock(), []
            code, _ = hq.start_send_pointer("h", "p", "T9", 14.0, lambda a: calls.append(a) or result, clock,
                                            clock.sleep)
            self.assertEqual((code, len(calls), clock.sleeps), (result[0], 1, []))

    def test_a_trust_dialog_drawn_after_tui_idle_is_answered_once(self):
        clock, answers = FakeClock(), []

        def trust():
            answers.append(clock.t)
            return "answered the folder-trust dialog for /h/w/fresh" if len(answers) >= 2 else None

        def sender(a):
            return (0, {"ok": True}) if answers and len(answers) >= 2 and clock.t >= 12 else (2, {"refused": NO_AGENT})
        code, payload = hq.start_send_pointer("h", "p", "T9", 0, sender, clock, clock.sleep, trust=trust)
        self.assertEqual(code, 0, payload)
        self.assertEqual(len(answers), 2)  # asked on each no-agent refusal until it answered once
        self.assertEqual(payload["folder_trust"], "answered the folder-trust dialog for /h/w/fresh")

    # ---- cmd_start end to end on an existing worktree
    def run_start(self, sender, clock, load1=31.2):
        def fake(args, timeout=30):
            if args[:2] == ["terminal", "create"]:
                return {"terminal": {"handle": "term_ours"}}
            if args[:2] == ["terminal", "wait"]:
                return {"satisfied": True}
            raise AssertionError(args)
        wt = next(w for w in FIXTURE["worktrees"] if not w.get("isMainWorktree"))
        args = SimpleNamespace(worktree_id=wt["worktreeId"], repo_id=None, name=None, shape="scout", deliver=None,
                               title="slow agent", task="Look.", done="report", agent="claude", user_asked=True,
                               for_kind=None, decision=None, from_scout=None)
        buf = io.StringIO()
        with mock.patch.object(hq, "DRY_RUN", False), mock.patch.object(hq, "orca_json", fake), \
                mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture({**FIXTURE, "load1": load1})), \
                mock.patch.object(hq, "copy_agent_settings", return_value=[]), \
                mock.patch.object(hq, "do_send", sender), mock.patch.object(hq.time, "monotonic", clock), \
                mock.patch.object(hq.time, "sleep", clock.sleep), contextlib.redirect_stdout(buf):
            try:
                hq.cmd_start(args)
                code = 0
            except SystemExit as e:
                code = e.code
        return code, json.loads(buf.getvalue())

    def test_start_delivers_the_brief_to_an_agent_that_comes_up_late(self):
        clock, sends = FakeClock(), []

        def sender(a):
            sends.append(a.text)
            return (0, {"ok": True, "delivered": "yes"}) if clock.t >= 60 else (2, {"refused": NO_AGENT})
        code, out = self.run_start(sender, clock)
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"])
        self.assertEqual(out["send"]["wait_budget_s"], 122)  # load 31.2
        self.assertEqual(out["launch_to_send_s"], 60.0)
        t = hq.load_state()["tasks"][out["task"]]
        self.assertEqual(t["status"], "running")
        self.assertEqual(t["launch_to_send_s"], 60.0)
        self.assertIn("load5", t)
        self.assertTrue(all(s.startswith(f"[from OpenHQ] Task {out['task']}: read ") for s in sends))
        self.assertFalse(hq.load_state().get("refusals"))  # the polls are quiet

    def test_start_with_no_agent_is_launch_failed_and_counted_once(self):
        clock, sends = FakeClock(), []
        code, out = self.run_start(lambda a: sends.append(a) or (2, {"ok": False, "refused": NO_AGENT}), clock)
        self.assertEqual(code, 1, out)
        self.assertFalse(out["ok"])
        t = hq.load_state()["tasks"][out["task"]]
        self.assertEqual(t["status"], "launch_failed")
        self.assertIn("no agent is known", t["problem"])
        self.assertLessEqual(clock.t, 122 + hq.START_SEND_POLL_S)
        self.assertGreater(len(sends), 1)
        self.assertEqual(sum(len(v) if isinstance(v, list) else 1
                             for v in (hq.load_state().get("refusals") or {}).values()), 1)

    def test_do_send_delivers_into_a_pane_whose_claude_has_no_orca_row_yet(self):
        hq._clock["now"] = None

        class Src:
            screen_tail = SCREEN_CLAUDE_NO_VERSION

            def terminals(_):
                return [{"handle": "term_new", "connected": True, "writable": True, "tabId": "t", "leafId": "l",
                         "worktreeId": "wt::/w/fresh", "lastOutputAt": None, "agentIdentity": None}]

            def worktrees(_):
                return [{"worktreeId": "wt::/w/fresh", "displayName": "fresh", "repo": "app", "agents": []}]

            def screen(_, handle):
                return {"tail": Src.screen_tail, "draft": None}
        sent = []

        def run(cmd, timeout=30, **kw):
            sent.append(cmd)
            return 0, json.dumps({"ok": True, "result": {"send": {"accepted": True}}}), ""
        args = lambda: SimpleNamespace(terminal="term_new", text="[from OpenHQ] Task T9: read it", enter=True,  # noqa: E731
                                       interrupt=False, force=False, user_asked=True, reason="start T9",
                                       confirm_s=0, no_render_retry=True, screen_agent=True, quiet_refusal=True)
        with mock.patch.object(hq, "LiveSource", Src), mock.patch.object(hq, "run", run), \
                mock.patch.object(hq, "DRY_RUN", False), mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "x"}):
            code, payload = hq.do_send(args())
            self.assertEqual(code, 0, payload)
            Src.screen_tail = SCREEN_SHELL_ECHO
            code, payload = hq.do_send(args())
            self.assertEqual(code, 2)
            self.assertIn("no agent is known", payload["refused"])
        self.assertEqual(len(sent), 1)


class LaunchRepair(TempState):
    """A launch_failed («no agent») task whose pane later shows an idle Claude agent with no prompt gets start's
    pointer typed once by the watcher, and runs."""

    H = "term_new"

    def seed(self, **kw):
        t = {"id": "T9", "title": "slow agent", "status": "launch_failed", "shape": "ship", "repo": "app",
             "agent": "claude", "worktree_id": "wt::/w/fresh", "workspace": "fresh",
             "handle": self.H, "created_ms": hq.now_ms() - 120_000, "problem": NO_AGENT, **kw}
        with hq.locked_state() as st:
            st.setdefault("tasks", {})["T9"] = t
        return t

    def snap(self, **row):
        return {"workspaces": [{"agents": [{"agent": "claude", "state": "done", "handle": self.H, "prompt": None,
                                            **row}]}], "attention": []}

    def run_pass(self, snap=None, screen=SCREEN_IDLE_CLAUDE, result=(0, {"ok": True, "delivered": "yes"})):
        sends = []
        fixed = hq.launch_repair_pass(snap or self.snap(), sender=lambda a: sends.append(a) or result,
                                      screen_fn=lambda h: {"tail": screen, "draft": None})
        return fixed, sends

    def test_the_pointer_is_typed_exactly_once_and_the_task_runs(self):
        self.seed()
        fixed, sends = self.run_pass()
        self.assertEqual(fixed, {"start_failed:T9"})
        self.assertEqual([a.text for a in sends], [hq.task_pointer({"id": "T9"})])
        self.assertEqual((sends[0].terminal, sends[0].force, sends[0].reason[:9]), (self.H, False, "start T9 "))
        t = hq.load_state()["tasks"]["T9"]
        self.assertEqual((t["status"], t["launch_repair"]["status"]), ("running", "delivered"))
        self.assertEqual(t["launch_problem"], NO_AGENT)
        for _ in range(2):  # later polls: nothing more
            self.assertEqual(self.run_pass(), (set(), []))
        with hq.locked_state() as st:  # even back at launch_failed, the marker holds
            st["tasks"]["T9"]["status"] = "launch_failed"
        self.assertEqual(self.run_pass(), (set(), []))

    def test_a_hand_delivered_pointer_no_longer_on_screen_is_not_typed_again(self):
        t = self.seed()
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime((t["created_ms"] + 60_000) / 1000))
        hq.ACTIONS_LOG.write_text(json.dumps({"ts": ts, "action": "send", "terminal": self.H, "intent": "ab12",
                                              "text": "[from OpenHQ] Task T9: read /h/briefs/T9.md and do it.",
                                              "enter": True, "delivered": "yes"}) + "\n")
        fixed, sends = self.run_pass()
        self.assertEqual((fixed, sends), (set(), []))
        t = hq.load_state()["tasks"]["T9"]
        self.assertEqual((t["status"], t["launch_repair"]["status"]), ("launch_failed", "skipped"))
        self.assertEqual(self.run_pass(), (set(), []))

    def test_an_intent_with_no_outcome_counts_as_typed_and_a_refused_send_does_not(self):
        t = self.seed()
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime((t["created_ms"] + 5_000) / 1000))
        text = hq.task_pointer({"id": "T9"})
        refused = {"ts": ts, "action": "send", "terminal": self.H, "text": text, "refused": NO_AGENT}
        intent = {"ts": ts, "action": "send_intent", "terminal": self.H, "intent": "cd34", "text": text}
        hq.ACTIONS_LOG.write_text(json.dumps(refused) + "\n")
        self.assertFalse(hq.pointer_sent_since("T9", self.H, t["created_ms"]))
        hq.ACTIONS_LOG.write_text(json.dumps(refused) + "\n" + json.dumps(intent) + "\n")
        self.assertTrue(hq.pointer_sent_since("T9", self.H, t["created_ms"]))
        no = {**intent, "action": "send", "delivered": "no"}
        hq.ACTIONS_LOG.write_text(json.dumps(intent) + "\n" + json.dumps(no) + "\n")
        self.assertFalse(hq.pointer_sent_since("T9", self.H, t["created_ms"]))
        self.assertFalse(hq.pointer_sent_since("T10", self.H, t["created_ms"]))

    def test_the_pointer_on_screen_marks_it_skipped(self):
        self.seed()
        screen = SCREEN_IDLE_CLAUDE[:3] + ["❯ [from OpenHQ] Task T9: read /h/x.md and do it."] + SCREEN_IDLE_CLAUDE[3:]
        self.assertEqual(self.run_pass(screen=screen), (set(), []))
        self.assertEqual(hq.load_state()["tasks"]["T9"]["launch_repair"]["status"], "skipped")

    def test_never_typed_into_a_shell_a_dialog_a_busy_agent_or_a_used_one(self):
        self.seed()
        cases = [("plain shell screen", None, SCREEN_SHELL_ECHO),
                 ("old Claude above a shell", None, SCREEN_OLD_CLAUDE_THEN_SHELL),
                 ("trust dialog", None, SCREEN_TRUST), ("permission dialog", None, SCREEN_PERMISSION),
                 ("busy screen", None, SCREEN_BUSY), ("typed text", None, SCREEN_TYPED),
                 ("no agent row", {"workspaces": [], "attention": []}, SCREEN_IDLE_CLAUDE),
                 ("row working", self.snap(state="working"), SCREEN_IDLE_CLAUDE),
                 ("row waiting", self.snap(state="waiting"), SCREEN_IDLE_CLAUDE),
                 ("not claude", self.snap(agent="codex"), SCREEN_IDLE_CLAUDE),
                 ("already had a prompt", self.snap(prompt="what's up"), SCREEN_IDLE_CLAUDE)]
        for name, snap, screen in cases:
            self.assertEqual(self.run_pass(snap=snap, screen=screen), (set(), []), name)
        t = hq.load_state()["tasks"]["T9"]
        self.assertEqual(t["status"], "launch_failed")
        self.assertNotIn("launch_repair", t)

    def test_only_fresh_no_agent_claude_starts_are_repaired(self):
        now = hq.now_ms()
        for kw in ({"problem": "the agent's TUI did not become idle within 90 s; brief NOT sent"},
                   {"created_ms": now - (hq.LAUNCH_REPAIR_MAX_MIN + 1) * 60_000}, {"agent": "codex"},
                   {"handle": None}, {"closed_ms": now}, {"dry_run": True}, {"launch_repair": {"status": "typing"}},
                   {"status": "running"}):
            self.seed(**kw)
            self.assertEqual(self.run_pass(), (set(), []), kw)
        self.seed()
        with hq.locked_state() as st:  # relaunched in the same worktree
            st["tasks"]["T10"] = {"id": "T10", "status": "running", "worktree_id": "wt::/w/fresh",
                                  "created_ms": hq.now_ms()}
        self.assertEqual(self.run_pass(), (set(), []))

    def test_a_refused_try_types_nothing_and_may_retry_until_it_gives_up(self):
        self.seed()
        busy = (2, {"ok": False, "refused": "terminal printed 1.0s ago; it is still rendering"})
        for n in range(1, hq.LAUNCH_REPAIR_TRIES + 1):
            fixed, sends = self.run_pass(result=busy)
            self.assertEqual((fixed, len(sends)), (set(), 1))
            rep = hq.load_state()["tasks"]["T9"]["launch_repair"]
            self.assertEqual((rep["refusals"], rep["status"]),
                             (n, "refused" if n < hq.LAUNCH_REPAIR_TRIES else "gave_up"))
        self.assertEqual(self.run_pass(), (set(), []))

    def test_a_maybe_typed_pointer_is_never_retried(self):
        self.seed()
        fixed, sends = self.run_pass(result=(1, {"ok": False, "delivered": "unknown"}))
        self.assertEqual((fixed, len(sends)), (set(), 1))
        t = hq.load_state()["tasks"]["T9"]
        self.assertEqual((t["status"], t["launch_repair"]["status"]), ("launch_failed", "delivery unknown"))
        self.assertEqual(self.run_pass(), (set(), []))

    def test_start_failed_says_the_watcher_repairs_it(self):
        now = hq.now_ms()
        t = self.seed(created_ms=now - 60_000)
        (it,) = hq.start_failed_items(hq.load_state(), now)
        self.assertIn("the watcher types its pointer", it["why"])
        old = {**t, "created_ms": now - (hq.LAUNCH_REPAIR_MAX_MIN + 5) * 60_000}
        (it,) = hq.start_failed_items({"tasks": {"T9": old}}, now)
        self.assertNotIn("the watcher types", it["why"])


class OrphanedFailedStartRow(TempState):
    def test_a_launch_failed_tasks_orphaned_pane_keeps_its_agent_row(self):
        """The first terminal of a fresh worktree is often an orphaned PTY; the launch repair needs its Orca row, so
        a recent launch_failed task's orphaned pane is in view like a running task's."""
        data, state, wt, term = with_task("", created=NOW - 600_000)
        agent = next(a for a in wt["agents"] if a["paneKey"] == f"{term['tabId']}:{term['leafId']}")
        agent.update(prompt=None, lastAssistantMessage=None)
        pane = f"{term['tabId']}:{term['leafId']}"
        term.update(orphaned=True, tabId=OrphanedPaneT190.PTY, leafId=OrphanedPaneT190.PTY, recordedPaneKey=pane,
                    connected=True, writable=True)
        state["tasks"]["T1"].update(status="launch_failed", handle=term["handle"], problem=NO_AGENT, agent="claude")
        rows = lambda s: [a for w in s["workspaces"] for a in w["agents"] if a["handle"] == term["handle"]]  # noqa: E731
        self.addCleanup(hq._clock.update, {"now": None})
        snap = snapshot(copy.deepcopy(data), state=copy.deepcopy(state))
        self.assertEqual([(r["agent"], r["state"], r["prompt"] or None) for r in rows(snap)],
                         [("claude", "done", None)])
        with hq.locked_state() as st:  # the watcher's pass on that real snapshot row types the pointer once
            st["tasks"] = copy.deepcopy(state["tasks"])
        sends = []
        with mock.patch.object(hq, "now_ms", return_value=NOW):
            fixed = hq.launch_repair_pass(snap, sender=lambda a: sends.append(a.text) or (0, {"ok": True}),
                                          screen_fn=lambda h: {"tail": SCREEN_IDLE_CLAUDE})
        self.assertEqual((fixed, sends), ({"start_failed:T1"}, [hq.task_pointer({"id": "T1"})]))
        state["tasks"]["T1"]["created_ms"] = NOW - (hq.LAUNCH_REPAIR_MAX_MIN + 5) * 60_000  # old: out, as before
        self.assertEqual(rows(snapshot(data, state=state)), [])


class StartOrcaGate(StartBase):
    """A start is gated on Orca answering (`orca status` within 10 s), and Orca reads that time out during the launch
    are retried after 90 s; writes never are."""

    CONF = {**hq.RESOURCE_DEFAULTS, "enabled": True}

    def setUp(self):
        super().setUp()
        p = mock.patch("sys.stderr", io.StringIO())  # the retry lines
        p.start()
        self.patches.append(p)

    def tearDown(self):
        hq.ORCA_RETRY.update(on=False, slept=0.0, n=0)
        super().tearDown()

    def test_a_fast_orca_starts_a_slow_orca_waits_and_force_does_not_lift_it(self):
        res = {"free_gb": 100, "load1": 12, "cores": 8}
        self.assertIsNone(hq.resource_refusal({**res, "orca_probe_s": 1.2}, self.CONF))
        self.assertIsNone(hq.resource_refusal(res, self.CONF))  # no probe value: never refuses
        slow = hq.resource_refusal({**res, "orca_probe_s": 12.0}, self.CONF)
        self.assertIn("Orca answered `orca status` in 12 s", slow)
        self.assertIsNotNone(hq.resource_refusal({**res, "orca_probe_s": 12.0}, self.CONF, force=True))
        self.assertIsNone(hq.resource_refusal({**res, "orca_probe_s": 12.0}, {**self.CONF, "enabled": False}))
        with mock.patch.object(hq, "run", return_value=(124, "", "timeout after 15s")):
            self.assertEqual(hq.LiveSource().orca_probe(), float(hq.ORCA_PROBE_TIMEOUT_S))
        with mock.patch.object(hq, "run", return_value=(127, "", "no orca")):
            self.assertIsNone(hq.LiveSource().orca_probe())

    def test_cmd_start_refuses_on_a_slow_orca_with_a_retry_hint_and_no_task(self):
        class Slow(Fixture):
            def orca_probe(self):
                return 14.0
        args = SimpleNamespace(worktree_id=self.wt["worktreeId"], repo_id=None, name=None, shape="scout",
                               deliver=None, title="HAR check", task="Look.", done="report", agent="claude",
                               user_asked=True, for_kind=None, decision=None, from_scout=None, force_resources=True)
        out = io.StringIO()
        with mock.patch.object(hq, "DRY_RUN", False), mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "LiveSource", lambda: Slow(FIXTURE)), contextlib.redirect_stdout(out), \
                self.assertRaises(SystemExit) as e:
            hq.cmd_start(args)
        self.assertEqual(e.exception.code, 2)
        res = json.loads(out.getvalue())
        self.assertIn("Orca answered", res["refused"])
        self.assertEqual(res["retry_after_s"], hq.RES_RETRY_S)
        self.assertFalse((hq.load_state().get("tasks") or {}))

    def test_orca_reads_retry_during_a_launch_only_and_writes_never(self):
        calls, slept = [], []

        def run(cmd, timeout=30, **kw):
            calls.append(cmd[1:3])
            return (124, "", "timeout after 30s: orca worktree ps") if len(calls) < 3 else (0, '{"worktrees": []}', "")
        with mock.patch.object(hq, "run", side_effect=run), mock.patch.object(hq.time, "sleep", side_effect=slept.append):
            with self.assertRaises(RuntimeError):  # outside a launch: no retry, as before
                hq.orca_json(["worktree", "ps"])
            calls.clear()
            hq.ORCA_RETRY.update(on=True, slept=0.0, n=0)
            self.assertEqual(hq.orca_json(["worktree", "ps"]), {"worktrees": []})
            self.assertEqual(slept, [hq.ORCA_RETRY_S, hq.ORCA_RETRY_S])
            self.assertEqual(hq.ORCA_RETRY["slept"], 2 * hq.ORCA_RETRY_S)
            calls.clear()
            with self.assertRaises(RuntimeError):  # a write is never retried
                hq.orca_json(["worktree", "create", "--repo", "id:r"])
            self.assertEqual(len(calls), 1)

    def test_a_read_that_succeeded_is_never_retried_and_one_start_shares_a_budget(self):
        self.assertFalse(hq.orca_call_timed_out(0, '{"screen": "runtime_timeout timeout after 60s"}', ""))
        self.assertTrue(hq.orca_call_timed_out(124, "", "timeout after 30s: orca worktree ps"))
        self.assertTrue(hq.orca_call_timed_out(1, "", "runtime_timeout"))
        self.assertTrue(hq.orca_call_timed_out(0, '{"ok": false, "error": {"code": "runtime_timeout"}}', ""))
        self.assertFalse(hq.orca_call_timed_out(1, "", "no such terminal"))
        hq.ORCA_RETRY.update(on=True, slept=0.0, n=0)
        with mock.patch.object(hq, "run", return_value=(0, '{"screen": "timeout after 30s"}', "")), \
                mock.patch.object(hq.time, "sleep") as sl:
            self.assertEqual(hq.orca_json(["terminal", "read", "--terminal", "h"]), {"screen": "timeout after 30s"})
        sl.assert_not_called()
        with mock.patch.object(hq, "run", return_value=(124, "", "timeout after 30s")), \
                mock.patch.object(hq.time, "sleep") as sl:
            for _ in range(3):
                with self.assertRaises(RuntimeError):
                    hq.orca_json(["worktree", "ps"])
        self.assertEqual(sl.call_count, hq.ORCA_RETRIES_PER_START)

    def test_a_timed_out_terminal_create_takes_the_terminal_it_made(self):
        term = [hq.ORCA, "terminal", "create", "--worktree", "id:w1", "--command", "claude", "--title", "T9 · x",
                "--json"]
        seen = []

        def oj(args, timeout=30):
            seen.append(args[:2])
            if args[:2] == ["terminal", "create"]:
                raise RuntimeError("orca terminal create failed (124): timeout after 90s: orca terminal create")
            return {"terminals": [{"title": "T9 · x", "handle": "h-9", "worktreeId": "w1"}]}
        with mock.patch.object(hq, "orca_json", side_effect=oj), mock.patch.object(hq.time, "sleep") as sl:
            res = hq.orca_terminal_create(term, "w1")
        self.assertEqual(hq.find_key(res, "handle"), "h-9")
        self.assertEqual(seen, [["terminal", "create"], ["terminal", "list"]])  # never a second create
        sl.assert_not_called()

        def oj2(args, timeout=30):
            seen.append(args[:2])
            if args[:2] == ["terminal", "create"] and seen.count(["terminal", "create"]) == 1:
                raise RuntimeError("orca terminal create failed (124): timeout after 90s")
            return {"terminals": []} if args[:2] == ["terminal", "list"] else {"handle": "h-new"}
        seen.clear()
        with mock.patch.object(hq, "orca_json", side_effect=oj2), mock.patch.object(hq.time, "sleep") as sl:
            self.assertEqual(hq.find_key(hq.orca_terminal_create(term, "w1"), "handle"), "h-new")
        sl.assert_called_once_with(hq.ORCA_RETRY_S)
        lists = []  # it shows up during the wait, retitled by the agent: found before a second create

        def oj3(args, timeout=30):
            seen.append(args[:2])
            if args[:2] == ["terminal", "create"]:
                raise RuntimeError("orca terminal create failed (124): timeout after 90s")
            lists.append(1)
            return {"terminals": [] if len(lists) == 1 else [{"title": "T9 ✳ Claude Code", "handle": "h-late"}]}
        seen.clear()
        with mock.patch.object(hq, "orca_json", side_effect=oj3), mock.patch.object(hq.time, "sleep"):
            self.assertEqual(hq.find_key(hq.orca_terminal_create(term, "w1"), "handle"), "h-late")
        self.assertEqual(seen.count(["terminal", "create"]), 1)
        with mock.patch.object(hq, "orca_json", side_effect=RuntimeError("orca terminal create: bad flag")):
            with self.assertRaises(RuntimeError):  # not a timeout: raised at once
                hq.orca_terminal_create(term, "w1")

    def test_await_new_worktree_survives_a_slow_worktree_ps(self):
        n = []

        def oj(args, timeout=30):
            n.append(1)
            if len(n) == 1:
                raise RuntimeError("orca worktree ps failed (124): timeout after 30s: orca worktree ps --json")
            return {"worktrees": [{"repoId": "r1", "path": "/w/name-x", "worktreeId": "w9", "liveTerminalCount": 1}]}
        with mock.patch.object(hq, "orca_json", side_effect=oj), mock.patch.object(hq.time, "sleep"):
            self.assertEqual(hq.await_new_worktree("r1", "name-x")["id"], "w9")

    def test_a_launch_turns_the_retry_on_and_always_off_again(self):
        states = []

        def fake(args, timeout=30):
            states.append(hq.ORCA_RETRY["on"])
            if args[:2] == ["terminal", "create"]:
                hq.ORCA_RETRY["slept"] += 90  # as if one read had been retried
                return {"terminal": {"handle": "term_ours"}}
            raise RuntimeError("orca terminal wait: boom")
        args = SimpleNamespace(worktree_id=self.wt["worktreeId"], repo_id=None, name=None, shape="scout",
                               deliver=None, title="retry flag", task="Look.", done="report", agent="claude",
                               user_asked=True, for_kind=None, decision=None, from_scout=None)
        with mock.patch.object(hq, "DRY_RUN", False), mock.patch.object(hq, "orca_json", fake), \
                mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture(FIXTURE)), \
                mock.patch.object(hq, "copy_agent_settings", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            hq.cmd_start(args)
        self.assertTrue(states and all(states))
        self.assertFalse(hq.ORCA_RETRY["on"])
        t = next(iter(hq.load_state()["tasks"].values()))
        self.assertEqual((t["status"], t["orca_retry_s"]), ("launch_failed", 90))


class StartNameReuse(TempState):
    """One worktree per --name: Orca answers `worktree create --name X` on an existing X with X-2, X-3 …, so a start
    reuses X of failed starts, refuses an alive X and names a fresh X-<n> for finished work. Orca, ps and git are
    mocked throughout; no test starts anything live."""

    UL = "rid-app"
    WID = UL + "::/w/probe"
    SHELL = {"handle": "term_sh", "worktreeId": WID, "connected": True, "writable": True, "tabId": "t1",
             "leafId": "l1", "preview": "direnv: loading\n➜  probe git:(probe)"}
    FAILED = {"id": "T40", "status": "launch_failed", "repo": "app", "worktree_id": WID, "title": "probe",
              "problem": "orca terminal read failed (124): timeout after 15s"}

    def setUp(self):
        super().setUp()
        self.seed(T40=dict(self.FAILED))  # the failed start a retry comes after

    def data(self, agents=(), terms=None, main=False):
        wt = {"worktreeId": self.WID, "repoId": self.UL, "repo": "app", "path": "/w/probe",
              "displayName": "probe", "isMainWorktree": main, "agents": list(agents)}
        return {**FIXTURE, "worktrees": FIXTURE["worktrees"] + [wt],
                "terminals": FIXTURE["terminals"] + list([self.SHELL] if terms is None else terms)}

    def seed(self, **tasks):
        with hq.locked_state() as st:
            st.setdefault("tasks", {}).update(tasks)

    def start(self, data, procs=(), took=None, wait_raises=False, name="probe", held=(), **kw):
        calls = []

        def fake(args, timeout=30):
            calls.append(list(args))
            if args[:2] == ["terminal", "create"]:
                return {"terminal": {"handle": "term_ours"}}
            if args[:2] == ["terminal", "wait"]:
                if wait_raises:
                    raise RuntimeError("orca terminal wait failed (124): timeout after 100s: orca terminal wait")
                return {"satisfied": True}
            if args[:2] == ["worktree", "create"] and getattr(self, "create_times_out", False):
                raise RuntimeError("orca worktree create failed (124): timeout after 90s: orca worktree create")
            raise AssertionError(args)  # a `worktree create` lands here: a listed --name is never created
        args = SimpleNamespace(worktree_id=None, repo_id=self.UL, name=name, shape="scout", deliver=None,
                               title=kw.pop("title", "probe"), task="Look.", done="report", agent="claude",
                               user_asked=True, for_kind=None, decision=None, from_scout=None, **kw)
        procs_patch = (mock.patch.object(hq, "agent_procs_in", side_effect=procs)
                       if isinstance(procs, Exception) or callable(procs)
                       else mock.patch.object(hq, "agent_procs_in", return_value=list(procs)))
        with mock.patch.object(hq, "DRY_RUN", False), mock.patch.object(hq, "orca_json", fake), \
                mock.patch.object(hq, "load_policy", return_value={}), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture(data)), procs_patch, \
                mock.patch.object(hq, "worktree_held_work", return_value=list(held)), \
                mock.patch.object(hq, "start_took_brief", return_value=took) as reread, \
                mock.patch.object(hq, "copy_agent_settings", return_value=[]), \
                mock.patch.object(hq, "do_send", return_value=(0, {"ok": True})):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as e:
                hq.cmd_start(args)
        self.reread_calls = reread.call_count
        return e.exception.code, json.loads(buf.getvalue()), calls

    # ---- (1) reuse
    def test_a_failed_starts_worktree_with_only_a_shell_is_reused_and_never_created(self):
        code, out, calls = self.start(self.data())
        self.assertEqual(code, 0, out)
        self.assertIn("reused, not created again", out["worktree_reused"])
        self.assertFalse([c for c in calls if c[:2] == ["worktree", "create"]])
        tc = next(c for c in calls if c[:2] == ["terminal", "create"])
        self.assertEqual(tc[tc.index("--worktree") + 1], f"id:{self.WID}")
        t = hq.load_state()["tasks"][out["task"]]
        self.assertEqual((t["status"], t["worktree_id"]), ("running", self.WID))
        self.assertIn("reused", t["worktree_reused"])

    def test_finished_work_is_never_inherited_the_start_takes_a_fresh_name(self):
        # HQ names the fresh worktree itself instead of Orca's silent X-2 or a stalled refusal
        cases = {"done task": {"T52": {"id": "T52", "status": "done", "repo": "app", "worktree_id": self.WID,
                                       "result": "HQ-RESULT: done"}},
                 "no task names it": {"T40": {**self.FAILED, "worktree_id": "elsewhere"}}}
        for label, seed in cases.items():
            with hq.locked_state() as st:
                st["tasks"] = {"T40": dict(self.FAILED), **seed}
                st.pop("last_start_ms", None)
            fresh = {"id": self.UL + "::/w/probe-2", "path": "/w/probe-2", "live_terminals": 0}
            self.create_times_out = True
            with mock.patch.object(hq, "await_new_worktree", return_value=fresh) as aw:
                code, out, calls = self.start(self.data(), title=f"probe {label}")
            self.create_times_out = False
            self.assertEqual(code, 0, (label, out))
            create = next(c for c in calls if c[:2] == ["worktree", "create"])
            self.assertEqual(create[create.index("--name") + 1], "probe-2", label)
            self.assertEqual(aw.call_args[0][1], "probe-2")
            self.assertNotIn(self.WID, aw.call_args.kwargs["known"] ^ {x["worktreeId"] for x in self.data()["worktrees"]})
            t = hq.load_state()["tasks"][out["task"]]
            self.assertEqual((t["workspace"], t["worktree_id"]), ("probe-2", fresh["id"]), label)

    def test_a_failed_starts_worktree_holding_work_is_refused_for_good(self):
        cases = {"2 uncommitted file(s)": dict(held=["2 uncommitted file(s)"]),
                 "1 commit(s) on no remote": dict(held=["1 commit(s) on no remote"])}
        for want, c in cases.items():
            with hq.locked_state() as st:
                st["tasks"] = {"T40": dict(self.FAILED), **c.get("seed", {})}
            code, out, calls = self.start(self.data(), held=c.get("held", ()))
            self.assertEqual(code, 2, (want, out))
            self.assertIn(want, out["refused"])
            self.assertNotIn("retry_after_s", out, want)  # a stored row gets the FIX, not an endless retry
            self.assertFalse([x for x in calls if x[:2] in (["terminal", "create"], ["worktree", "create"])], want)

    def test_alive_by_task_status_alone_refuses(self):
        self.seed(T50={"id": "T50", "status": "running", "repo": "app", "worktree_id": self.WID, "title": "x"})
        code, out, calls = self.start(self.data())
        self.assertEqual(code, 2, out)
        self.assertIn("task T50 is running there", out["refused"])
        self.assertEqual(out["retry_after_s"], hq.NAME_RETRY_S)  # transient: a queued row retries
        self.assertFalse([c for c in calls if c[:1] == ["terminal"] or c[:1] == ["worktree"]])

    def test_alive_by_terminal_alone_refuses_for_each_agent_signal(self):
        cases = {
            "an Orca agent row": (self.data(agents=[{"paneKey": "t1:l1", "state": "idle"}]), ()),
            "runs agent": (self.data(terms=[{**self.SHELL, "agentIdentity": "claude"}]), ()),
            "shows an agent screen": (self.data(terms=[{**self.SHELL, "preview": "x\n  ⏵⏵ bypass permissions on "
                                                                                  "(shift+tab to cycle)"}]), ()),
            "agent process 4242 codex": (self.data(), ["4242 codex"]),  # no Claude screen: the process counts
        }
        for want, (data, procs) in cases.items():
            code, out, calls = self.start(data, procs=procs)
            self.assertEqual(code, 2, (want, out))
            self.assertIn(want, out["refused"])
            self.assertIn("orca terminal close", out["refused"])  # names the exits
            self.assertEqual(out["retry_after_s"], hq.NAME_RETRY_S)
            self.assertFalse([c for c in calls if c[:2] in (["terminal", "create"], ["worktree", "create"])], want)

    def test_both_signals_refuse_and_name_both(self):
        self.seed(T51={"id": "T51", "status": "running", "repo": "app", "worktree_id": self.WID, "title": "x"})
        code, out, _ = self.start(self.data(agents=[{"paneKey": "t1:l1", "state": "working"}]))
        self.assertEqual(code, 2, out)
        self.assertIn("task T51", out["refused"])
        self.assertIn("Orca agent row (working)", out["refused"])

    def test_a_dead_pane_does_not_block_reuse(self):
        dead = {**self.SHELL, "connected": False, "agentIdentity": "claude"}
        code, out, _ = self.start(self.data(terms=[dead]))
        self.assertEqual(code, 0, out)
        self.assertIn("worktree_reused", out)

    def test_unreadable_signals_refuse_transiently(self):
        code, out, calls = self.start(self.data(), procs=RuntimeError("ps failed (124): timeout"))
        self.assertEqual(code, 2, out)
        self.assertIn("cannot be read", out["refused"])
        self.assertEqual(out["retry_after_s"], hq.NAME_RETRY_S)
        self.assertNotIn("refusals", hq.load_state())  # transient: no refusal shape recorded

    def test_lsof_exit_1_with_only_stderr_is_an_unread_signal(self):
        def runner(cmd, timeout=10):
            if cmd[0] == "ps":
                return 0, "4242 1 01:00 /usr/local/bin/claude --model x\n", ""
            return 1, "", "lsof: WARNING: can't stat() …"
        with self.assertRaises(RuntimeError):
            hq.agent_procs_in("/w/probe", runner)
        ok = lambda cmd, timeout=10: ((0, "4242 1 01:00 node /x/bin/claude\n", "") if cmd[0] == "ps"
                                      else (0, "p4242\nn/w/probe/apps\n", ""))
        self.assertEqual(hq.agent_procs_in("/w/probe", ok), ["4242 claude"])
        self.assertEqual(hq.agent_procs_in("/w/probe-2", ok), [])  # a sibling folder is not «below» it

    def test_a_main_checkout_name_refuses_for_good(self):
        code, out, _ = self.start(self.data(main=True))
        self.assertEqual(code, 2, out)
        self.assertIn("main checkout or the HQ home", out["refused"])
        self.assertNotIn("retry_after_s", out)

    def test_an_agent_that_comes_up_during_the_wait_stops_the_launch_before_anything_is_written(self):
        n = []

        def procs(path):
            n.append(path)
            return [] if len(n) == 1 else ["777 claude"]  # free at the check, alive right before the launch
        code, out, calls = self.start(self.data(), procs=procs)
        self.assertEqual(code, 1, out)
        self.assertIn("nothing typed", out["problem"])
        self.assertFalse([c for c in calls if c[:2] == ["terminal", "create"]])
        self.assertNotIn("guards_copied", out)  # the check runs before copy_agent_settings
        self.assertEqual(hq.load_state()["tasks"][out["task"]]["status"], "launch_failed")

    def test_a_reused_worktree_gone_before_the_launch_is_nothing_typed(self):
        data, gone = self.data(), {**FIXTURE}
        reads = []

        class Shrinking(Fixture):
            def worktrees(self):
                reads.append(1)
                return data["worktrees"] if len(reads) == 1 else gone["worktrees"]
        with mock.patch.object(hq, "DRY_RUN", False):
            code, out, calls = self.start(data, procs=())  # control: listed at both reads
        self.assertEqual(code, 0, out)
        with hq.locked_state() as st:
            st["tasks"] = {"T40": dict(self.FAILED)}
            st.pop("last_start_ms", None)
        orig = Fixture
        try:
            globals()["Fixture"] = Shrinking
            code, out, calls = self.start(data, procs=(), title="probe again")
        finally:
            globals()["Fixture"] = orig
        self.assertEqual(code, 1, out)
        self.assertIn("gone from Orca's list", out["problem"])
        self.assertFalse([c for c in calls if c[:2] == ["terminal", "create"]])

    def test_a_name_that_appears_before_the_create_is_never_created_as_x_2(self):
        appear = self.data()
        reads = []

        class Late(Fixture):
            def worktrees(self):
                reads.append(1)
                return FIXTURE["worktrees"] if len(reads) == 1 else appear["worktrees"]
        orig = Fixture
        try:
            globals()["Fixture"] = Late
            with hq.locked_state() as st:
                st["tasks"] = {}
            code, out, calls = self.start(appear, procs=())
        finally:
            globals()["Fixture"] = orig
        self.assertEqual(code, 2, out)
        self.assertIn("appeared while this start ran", out["refused"])
        self.assertEqual(out["retry_after_s"], hq.NAME_RETRY_S)
        self.assertFalse([c for c in calls if c[:2] == ["worktree", "create"]])
        self.assertEqual(hq.load_state().get("tasks"), {})  # refused before any task record

    # ---- an Orca read that times out counts as ALIVE
    TIMEOUT = "orca terminal list failed (124): timeout after 30s: orca terminal list"

    def test_orca_timeout_on_the_reuse_check_refuses_never_reuses(self):
        test = self

        class Slow(Fixture):
            def terminals(self):
                raise RuntimeError(test.TIMEOUT)
        orig = Fixture
        try:
            globals()["Fixture"] = Slow
            code, out, calls = self.start(self.data(), procs=())
        finally:
            globals()["Fixture"] = orig
        self.assertEqual(code, 2, out)
        self.assertIn("Orca unreadable, retry", out["refused"])
        self.assertIn("counts as alive", out["refused"])
        self.assertEqual(out["retry_after_s"], hq.NAME_RETRY_S)
        self.assertFalse([c for c in calls if c[:2] in (["terminal", "create"], ["worktree", "create"])])

    def test_orca_timeout_before_a_fresh_create_refuses_and_creates_no_suffixed_worktree(self):
        reads, test = [], self

        class Slow(Fixture):
            def worktrees(self):
                reads.append(1)
                if len(reads) > 1:  # start_prepare's read answered; the one right before the create times out
                    raise RuntimeError(test.TIMEOUT.replace("terminal list", "worktree ps"))
                return FIXTURE["worktrees"]
        orig = Fixture
        try:
            globals()["Fixture"] = Slow
            with hq.locked_state() as st:
                st["tasks"] = {}
            self.create_times_out = True  # a create would be caught by await_new_worktree: it must never run
            code, out, calls = self.start(FIXTURE, name="second")
            self.create_times_out = False
        finally:
            globals()["Fixture"] = orig
        self.assertEqual(code, 2, out)
        self.assertIn("Orca unreadable, retry", out["refused"])
        self.assertIn("nothing created", out["refused"])
        self.assertEqual(out["retry_after_s"], hq.NAME_RETRY_S)
        self.assertFalse([c for c in calls if c[:2] == ["worktree", "create"]])
        self.assertEqual(hq.load_state().get("tasks"), {})

    def test_orca_timeout_right_before_typing_into_a_reused_worktree_types_nothing(self):
        reads, test = [], self

        class Slow(Fixture):
            def terminals(self):
                reads.append(1)
                if len(reads) > 1:  # the reuse check answered; the re-check before typing times out
                    raise RuntimeError(test.TIMEOUT)
                return super().terminals()
        orig = Fixture
        try:
            globals()["Fixture"] = Slow
            code, out, calls = self.start(self.data(), procs=())
        finally:
            globals()["Fixture"] = orig
        self.assertEqual(code, 1, out)
        self.assertIn("Orca unreadable, retry", out["problem"])
        self.assertIn("nothing typed", out["problem"])
        self.assertFalse([c for c in calls if c[:2] == ["terminal", "create"]])

    def test_an_agent_no_running_task_owns_is_marked_through_cmd_start(self):
        code, out, _ = self.start(self.data(terms=[{**self.SHELL, "agentIdentity": "claude"}]))
        self.assertEqual(code, 2, out)
        self.assertIn(f"{hq.NAME_STUCK_MARK} (launch_failed T40)", out["refused"])
        self.seed(T50={"id": "T50", "status": "running", "repo": "app", "worktree_id": self.WID, "title": "x"})
        code, out, _ = self.start(self.data(terms=[{**self.SHELL, "agentIdentity": "claude"}]), title="other")
        self.assertEqual(code, 2, out)
        self.assertNotIn(hq.NAME_STUCK_MARK, out["refused"])

    # ---- unit: start_name_reuse
    def test_a_pending_start_with_that_name_refuses_and_an_old_failed_one_does_not(self):
        now = 1_800_000_000_000
        st = {"tasks": {"T70": {"id": "T70", "status": "launch_failed", "repo": "app", "workspace": "fresh",
                                "worktree_id": None, "created_ms": now - 60_000}}}
        w, why, transient, _ = hq.start_name_reuse(st, FIXTURE["worktrees"], None, "app", self.UL, "fresh",
                                                   now=now)
        self.assertEqual((w, transient), (None, True))
        self.assertIn("T70 (launch_failed)", why)
        st["tasks"]["T70"]["created_ms"] = now - hq.START_NAME_PENDING_MS - 1
        self.assertEqual(hq.start_name_reuse(st, FIXTURE["worktrees"], None, "app", self.UL, "fresh", now=now)[:2],
                         (None, None))  # not listed, nothing pending: a plain create
        st["tasks"]["T71"] = {"id": "T71", "status": "running", "repo": "app", "workspace": "fresh",
                              "worktree_id": self.UL + "::/w/fresh"}  # Orca's list lags behind a running task
        self.assertIn("T71 (running)", hq.start_name_reuse(st, FIXTURE["worktrees"], None, "app", self.UL,
                                                           "fresh", now=now)[1])

    def test_the_lock_check_takes_a_twin_by_name_or_folder_but_not_a_task_in_x_2(self):
        with hq.locked_state() as st:
            st["tasks"] = {"T72": {"id": "T72", "status": "running", "repo": "app", "workspace": "neat",
                                   "worktree_id": self.UL + "::/w/neat-2", "title": "x"}}  # in X-2
        with mock.patch.object(hq, "start_name_reuse", return_value=(None, None, True, None)), \
                mock.patch.object(hq, "await_new_worktree", return_value={"id": self.UL + "::/w/neat",
                                                                          "path": "/w/neat", "live_terminals": 0}):
            self.create_times_out = True
            code, out, calls = self.start(self.data(), name="neat")
            self.create_times_out = False
        self.assertNotIn("refused", out)  # T72 sits in X-2: not a twin of X
        with hq.locked_state() as st:
            st["tasks"]["T73"] = {"id": "T73", "status": "running", "repo": "app", "workspace": "neat",
                                  "worktree_id": None, "title": "y"}
            st["tasks"][out["task"]]["status"] = "done"  # the first sub-case's own task (in X): closed
            st.pop("last_start_ms", None)
        with mock.patch.object(hq, "start_name_reuse", return_value=(None, None, True, None)):
            code, out, _ = self.start(self.data(), name="neat", title="other")
        self.assertEqual(code, 2, out)
        self.assertIn("T73 started there", out["refused"])

    def test_worktree_held_work_reads_git_and_raises_when_it_cannot(self):
        def git(status="", remote="origin\n", count="0\n", branches=("main",), log=None):
            def runner(cmd, timeout=20):
                (log if log is not None else []).append(cmd[3:])
                if "status" in cmd:
                    return 0, status, ""
                if cmd[3:] == ["remote"]:
                    return 0, remote, ""
                if "--abbrev-ref" in cmd:
                    return 0, "t9-branch\n", ""
                if "--verify" in cmd:
                    return (0 if cmd[-1].removeprefix("refs/heads/") in branches else 1), "", ""
                return 0, count, ""
            return runner
        self.assertEqual(hq.worktree_held_work("/w", git()), [])
        self.assertEqual(hq.worktree_held_work("/w", git(" M a.py\n?? b\n", count="3\n")),
                         ["2 uncommitted file(s)", "3 commit(s) on no remote"])
        log = []  # a repo with no remote (`--not --remotes` = its whole history) counts beyond local main
        self.assertEqual(hq.worktree_held_work("/w", git(remote="", log=log), repo="notes"), [])
        self.assertIn(["rev-list", "--count", "main..HEAD"], log)
        self.assertEqual(hq.worktree_held_work("/w", git(remote="", count="2\n", branches=("master",))),
                         ["2 commit(s) not in local master"])
        with self.assertRaises(RuntimeError):
            hq.worktree_held_work("/w", git(remote="", branches=()))
        with self.assertRaises(RuntimeError):
            hq.worktree_held_work("/w", lambda cmd, timeout=20: (128, "", "not a git repository"))

    # ---- (2) await_new_worktree and the timeout re-read
    def test_await_new_worktree_takes_orcas_suffix_twin_not_the_old_worktree(self):
        rows = [{"repoId": "r1", "path": "/w/x", "worktreeId": "old", "liveTerminalCount": 1},
                {"repoId": "r1", "path": "/w/x-2", "worktreeId": "new", "liveTerminalCount": 1},
                {"repoId": "r1", "path": "/w/x-2b", "worktreeId": "other", "liveTerminalCount": 1}]
        with mock.patch.object(hq, "orca_json", return_value={"worktrees": rows}), mock.patch.object(hq.time, "sleep"):
            self.assertEqual(hq.await_new_worktree("r1", "x", known={"old"})["id"], "new")
            self.assertEqual(hq.await_new_worktree("r1", "x")["id"], "old")  # no known ids: exact name first

    def test_start_took_brief_needs_a_running_turn_and_never_raises(self):
        mark = "[from OpenHQ] Task T9: read ~/b/T9.md and do it."

        def reader(screen=None, prompt=None, fail=False):
            def read(args, timeout=30):
                if fail:
                    raise RuntimeError("orca terminal read failed (124): timeout after 30s")
                if args[:2] == ["terminal", "read"]:
                    return {"terminal": screen or {"tail": [], "draft": None}}
                if args[:2] == ["terminal", "list"]:
                    return {"terminals": [{"handle": "h", "tabId": "a", "leafId": "b"}]}
                return {"worktrees": [{"agents": [{"paneKey": "a:b", "state": "working", "prompt": prompt}]}]}
            return read
        nap = lambda s: None
        busy = ["❯ " + mark] + SCREEN_BUSY
        self.assertIn("screen", hq.start_took_brief("h", "T9", reader({"tail": busy, "draft": ""}), nap))
        idle = ["❯ " + mark] + SCREEN_IDLE_CLAUDE  # a wrapped, unsubmitted pointer above an empty-looking composer
        self.assertIsNone(hq.start_took_brief("h", "T9", reader({"tail": idle, "draft": ""}), nap))
        self.assertIsNone(hq.start_took_brief("h", "T9", reader({"tail": busy, "draft": mark}), nap))
        self.assertIn("agent row", hq.start_took_brief("h", "T9", reader(prompt=mark), nap))
        self.assertIsNone(hq.start_took_brief("h", "T9", reader(prompt=mark.replace("T9", "T91")), nap))
        self.assertIsNone(hq.start_took_brief("h", "T9", reader(fail=True), nap))

    def test_a_launch_timeout_whose_agent_took_the_brief_is_running_not_launch_failed(self):
        code, out, _ = self.start(self.data(), wait_raises=True, took="screen: the brief pointer was submitted")
        self.assertEqual(code, 0, out)
        t = hq.load_state()["tasks"][out["task"]]
        self.assertEqual(t["status"], "running")
        self.assertIn("timeout", t["launch_timeout"])
        self.assertIn("screen", t["took_brief"])

    def test_a_launch_timeout_with_no_brief_on_the_pane_stays_launch_failed(self):
        code, out, _ = self.start(self.data(), wait_raises=True, took=None)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.reread_calls, 1)
        self.assertEqual(hq.load_state()["tasks"][out["task"]]["status"], "launch_failed")

    # ---- (3) cleanup tier
    def cleanup_row(self, name, tasks, facts=None, created=2_000):
        path = str(hq.WORKSPACES_ROOT / "app" / name)
        w = {"worktreeId": f"{self.UL}::{path}", "repoId": self.UL, "repo": "app", "path": path,
             "displayName": name, "branch": f"refs/heads/{name}", "agents": [], "createdAt": created}
        f = {"head": "abc", "in_base": True, "dirty": 0, "unpushed": 0, "prs": [], "children_open": [], **(facts or {})}
        return hq.cleanup_assess(w, f, [], {"tasks": tasks}, {}, "me"), w

    def test_cleanup_lists_an_orphan_suffix_twin_and_a_failed_start_worktree_for_the_users_go(self):
        base = str(hq.WORKSPACES_ROOT / "app" / "wt-x")
        t1 = {"T1": {"status": "done", "repo": "app", "result": "HQ-RESULT: done", "created_ms": 1_000,
                     "worktree_id": f"{self.UL}::{base}", "workspace": "wt-x"}}
        c, _ = self.cleanup_row("wt-x-2", t1)
        self.assertEqual((c["tier"], c["removable"]), ("launch_failed", True), c)
        self.assertIn("twin of wt-x", " ".join(c["reasons_ok"]))
        path = str(hq.WORKSPACES_ROOT / "app" / "wt-y")
        failed = {"T2": {"status": "launch_failed", "repo": "app", "worktree_id": f"{self.UL}::{path}"},
                  "T3": {"status": "abandoned", "repo": "app", "worktree_id": f"{self.UL}::{path}",
                         "problem": "orca worktree ps failed (124)"}}
        c, _ = self.cleanup_row("wt-y", failed)
        self.assertEqual(c["tier"], "launch_failed", c)
        self.assertNotIn("launch_failed", hq.AUTO_CLEANUP_TIERS)  # never auto-removed: the user's go only

    def test_cleanup_keeps_worktrees_with_work_out_of_the_tier(self):
        path = str(hq.WORKSPACES_ROOT / "app" / "wt-z")
        wid = f"{self.UL}::{path}"
        ran = {"T4": {"status": "launch_failed", "repo": "app", "worktree_id": wid},
               "T5": {"status": "done", "repo": "app", "worktree_id": wid, "result": "HQ-RESULT: done"}}
        self.assertNotEqual(self.cleanup_row("wt-z", ran)[0]["tier"], "launch_failed")
        revived = {"T6": {"status": "abandoned", "repo": "app", "worktree_id": wid, "revived_ms": 5,
                          "launch_problem": "orca terminal read failed (124)"}}  # it ran after its revive
        self.assertNotEqual(self.cleanup_row("wt-z", revived)[0]["tier"], "launch_failed")
        only_failed = {"T4": ran["T4"]}
        self.assertNotEqual(self.cleanup_row("wt-z", only_failed, {"in_base": False})[0]["tier"], "launch_failed")
        c, _ = self.cleanup_row("wt-z", only_failed, {"dirty": 2})
        self.assertFalse(c["removable"])  # a dirty tree still blocks
        self.assertIsNone(self.cleanup_row("wt-q-3", {})[0]["tier"])  # an X-<n> with no task of X anywhere
        base = str(hq.WORKSPACES_ROOT / "app" / "feature")
        old = {"T7": {"status": "done", "repo": "app", "worktree_id": f"{self.UL}::{base}", "created_ms": 1_000}}
        self.assertIsNone(self.cleanup_row("feature-2026", old)[0]["tier"])  # not an Orca suffix
        self.assertIsNone(self.cleanup_row("feature-2", old, created=500)[0]["tier"])  # made before X's task

    def test_cleanup_plan_guards_the_tier_with_live_deep_facts(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(hq, "WORKSPACES_ROOT", Path(d) / "none"):
            path = str(hq.WORKSPACES_ROOT / "app" / "wt-y")
            wid = f"{self.UL}::{path}"
            w = {"worktreeId": wid, "repoId": self.UL, "repo": "app", "path": path, "displayName": "wt-y",
                 "branch": "refs/heads/ul-y", "agents": [], "createdAt": 2_000}
            facts = {"head": "abc", "in_base": True, "dirty": 0, "unpushed": 0, "prs": [], "children_open": []}
            state = {"tasks": {"T2": {"status": "launch_failed", "repo": "app", "worktree_id": wid}}}

            class Src:
                deep = {"ignored": [".env"], "cwd_procs": 0, "remote_ok": True}
                def worktrees(self): return [w]
                def terminals(self): return []
                def me(self): return "me"
                def cleanup_facts(self, *a): return dict(facts)
                def deep_facts(self, p): return self.deep
            c = hq.cleanup_plan(Src(), state, {})["candidates"][0]
            self.assertEqual(c["tier"], "launch_failed")
            self.assertFalse(c["removable"])
            self.assertIn(".env", " ".join(c["blockers"]))
            Src.deep = {"ignored": [], "cwd_procs": 0, "remote_ok": True}
            self.assertTrue(hq.cleanup_plan(Src(), state, {})["candidates"][0]["removable"])
            Src.deep = {"ignored": [], "cwd_procs": 1, "remote_ok": True}  # the Orca shell's own cwd: not here
            self.assertTrue(hq.cleanup_plan(Src(), state, {})["candidates"][0]["removable"])
            for deep, want in (({"ignored": None, "cwd_procs": 1, "remote_ok": True}, "could not list ignored"),
                               ({"ignored": [], "cwd_procs": None, "remote_ok": True}, "could not check processes"),
                               ({"ignored": [], "cwd_procs": 0, "remote_ok": False}, "no branch on origin")):
                Src.deep = deep
                c = hq.cleanup_plan(Src(), state, {})["candidates"][0]
                self.assertIn(want, " ".join(c["blockers"]))
                self.assertFalse(c["removable"])




class AgentModelBase(StartBase):
    """The login's settings files live in the temp dir: the machine's own advisorModel never decides a result."""

    ADV = {"advisor": {"enabled": True}}

    def setUp(self):
        super().setUp()
        self.cfg = self.tmp / "cfg"
        (self.cfg / "projects").mkdir(parents=True)
        self.home = self.tmp / "hq-home"
        for p in (mock.patch.object(hq, "CLAUDE_PROJECTS", self.cfg / "projects"),
                  mock.patch.object(hq, "HQ_HOME", self.home)):
            p.start()
            self.addCleanup(p.stop)

    def settings(self, **kv):
        (self.cfg / "settings.json").write_text(json.dumps(kv))

    def typed(self, out):
        cmd = out["would_run"][-1]
        return cmd[cmd.index("--command") + 1]

    def refused(self, **kw):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit):
            self.start(capture=False, **kw)
        return json.loads(buf.getvalue().strip().splitlines()[-1])["refused"]


class AgentModelStart(AgentModelBase):
    def test_policy_agent_model_is_typed_and_an_explicit_flag_wins(self):
        pol = {"models": {"agent": "big-model[1m]"}}
        out = self.start(policy=pol)
        self.assertTrue(self.typed(out).startswith("claude --model 'big-model[1m]' --settings "), self.typed(out))
        t = json.loads(hq.STATE_FILE.read_text())["tasks"][out["task"]]
        self.assertIsNone(t["model_flag"])  # the explicit flag only; the typed one is the task's model
        self.assertEqual(t["model"], "big-model[1m]")
        out = self.start(policy=pol, model="small", title="other")
        self.assertTrue(self.typed(out).startswith("claude --model small --settings "))
        self.assertEqual(json.loads(hq.STATE_FILE.read_text())["tasks"][out["task"]]["model_flag"], "small")

    def test_no_agent_model_types_no_flag(self):
        self.settings(model="whatever-1")
        out = self.start()
        self.assertTrue(self.typed(out).startswith("claude --settings "))
        self.assertEqual(json.loads(hq.STATE_FILE.read_text())["tasks"][out["task"]]["model"], "whatever-1 (default)")

    def test_gate_refuses_an_advisor_default_only_while_nothing_is_typed(self):
        self.settings(model="adv-model-2", advisorModel="adv-model-2", other=1)
        why = self.refused(policy=self.ADV)
        self.assertIn("model gate", why)
        self.assertIn("settings.json", why)
        self.assertNotIn('\\"', why)  # the fix pastes as printed
        fix = why.split("Fix: ", 1)[1].split(" (or set", 1)[0]
        import subprocess
        subprocess.run(fix, shell=True, check=True)
        self.assertEqual(json.loads((self.cfg / "settings.json").read_text()), {"advisorModel": "adv-model-2",
                                                                               "other": 1})
        self.assertNotIn("refused", self.start(policy=self.ADV, title="again"))
        self.settings(model="adv-model-2", advisorModel="adv-model-2")
        self.assertNotIn("refused", self.start(policy={**self.ADV, "models": {"agent": "work-1"}}, title="typed"))
        self.assertNotIn("refused", self.start(policy={"advisor": {"enabled": True, "never_as_worker": False}},
                                               title="off"))
        self.assertNotIn("refused", self.start(policy={}, title="advisor off"))

    def test_gate_fix_sets_the_agent_model_and_reads_the_pinned_id(self):
        self.settings(model="adv-x")  # no advisorModel in the file: the pinned id names it
        pol = {**self.ADV, "models": {"advisor": "adv-x"}}
        why = self.refused(policy=pol)
        self.assertIn("model gate", why)

    def test_gate_refuses_a_model_pin_in_the_hq_home_local_settings(self):
        self.settings(advisorModel="adv-model-2")
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".claude" / "settings.local.json").write_text(json.dumps({"model": "adv-model-2"}))
        why = self.refused(policy=self.ADV)
        self.assertIn("settings.local.json", why)
        self.assertIn("inherits", why)

    def test_a_policy_agent_model_that_is_the_advisor_needs_the_owners_words(self):
        self.settings(advisorModel="adv-model-2")
        why = self.refused(policy={**self.ADV, "models": {"agent": "adv-model-2"}})
        self.assertIn("that is the advisor model", why)

    def test_policy_rejects_a_model_value_a_shell_would_split(self):
        self.assertTrue(hq.policy_problems({"models": {"agent": "opus; rm -rf x"}}))
        self.assertTrue(hq.policy_problems({"models": {"advisor": 5}}))
        self.assertTrue(hq.policy_problems({"models": "opus"}))
        self.assertEqual(hq.policy_problems({"models": {"agent": "claude-x-1", "advisor": "x[1m]"}}), [])


class ModelMismatch(AgentModelBase):
    STATUS = ["⏺ quoting [Adv 2.0] │ in prose above the box", "─" * 40, "❯ ", "─" * 40]

    def run_snap(self, label, policy, task_extra=None, state=None, agent_type="claude"):
        data = copy.deepcopy(FIXTURE)
        wt = next(w for w in data["worktrees"] if w["displayName"] == "Checkout flow redesign")
        agent = next(a for a in wt["agents"] if a["state"] == "done")
        agent["agentType"] = agent_type
        term = next(t for t in data["terminals"] if f"{t['tabId']}:{t['leafId']}" == agent["paneKey"])
        tail = self.STATUS + ([f"  [{label}] │ wt-x │ ctx 12%"] if label else [])
        data["screens"][term["handle"]] = {"tail": tail, "draft": None}
        st = state if state is not None else {"tasks": {"T7": {"id": "T7", "status": "running", "handle": term["handle"],
                                                              "repo": wt["repo"], "agent": "claude",
                                                              **(task_extra or {})}}}
        snap = snapshot(data, state=st, policy={**FULL_POLICY, **policy})
        return [i for i in snap["attention"] if i["kind"] == "model_mismatch"], st

    def test_another_family_than_the_agent_model_is_flagged_once_per_family(self):
        found, st = self.run_snap("Small 4.6", {"models": {"agent": "claude-big-5-5"}})
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["key"], "model_mismatch:T7:small")
        self.assertIn("not claude-big-5-5", found[0]["why"])
        self.assertEqual(st["tasks"]["T7"]["model_seen"]["seen"], "Small 4.6")
        self.assertEqual(self.run_snap("Big 5.5 (1M context)", {"models": {"agent": "claude-big-5-5"}})[0], [])

    def test_the_explicit_flag_is_the_expected_model(self):
        self.assertEqual(self.run_snap("Small 4.6", {"models": {"agent": "big"}}, {"model_flag": "small"})[0], [])

    def test_without_an_agent_model_only_the_advisor_family_counts_and_only_with_the_switch(self):
        self.settings(advisorModel="claude-adv-2-0")
        self.assertEqual(len(self.run_snap("Adv 2.0", self.ADV)[0]), 1)
        self.assertEqual(self.run_snap("Small 4.6", self.ADV)[0], [])
        self.assertEqual(self.run_snap("Adv 2.0", {})[0], [])

    def test_prose_above_the_box_other_agents_and_no_status_line_are_not_flagged(self):
        pol = {"models": {"agent": "big"}}
        self.assertEqual(self.run_snap(None, pol)[0], [])  # only the prose line quotes a label
        self.assertEqual(self.run_snap("Small 4.6", pol, agent_type="codex")[0], [])

    def test_the_read_is_throttled_and_a_screen_without_a_status_line_keeps_the_label(self):
        pol = {"models": {"agent": "big"}}
        data = copy.deepcopy(FIXTURE)
        wt = next(w for w in data["worktrees"] if w["displayName"] == "Checkout flow redesign")
        agent = next(a for a in wt["agents"] if a["state"] == "done")
        term = next(t for t in data["terminals"] if f"{t['tabId']}:{t['leafId']}" == agent["paneKey"])
        st = {"tasks": {"T7": {"id": "T7", "status": "running", "repo": "mobile-app", "handle": term["handle"],
                               "model_seen": {"ms": NOW - 60_000, "seen": "Small 4.6"}}}}
        hq._clock["now"] = NOW
        self.addCleanup(hq._clock.update, {"now": None})

        def poll():
            with mock.patch.dict(os.environ, {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}), \
                    mock.patch.object(hq, "status_line_model", wraps=hq.status_line_model) as read:
                snap = hq.collect(Fixture(data), state=st, policy={**FULL_POLICY, **pol})
            return snap, read.call_count
        snap, reads = poll()
        self.assertEqual(reads, 0)  # inside 15 min: the cached label
        self.assertEqual([i["key"] for i in snap["attention"] if i["kind"] == "model_mismatch"],
                         ["model_mismatch:T7:small"])
        st["tasks"]["T7"]["model_seen"]["ms"] = NOW - 16 * 60_000  # stale: read again; a bare screen keeps the label
        snap, reads = poll()
        self.assertEqual(reads, 1)
        self.assertEqual(snap["_updates"]["model_seen"]["T7"]["seen"], "Small 4.6")

    def test_no_switch_and_no_agent_model_reads_no_status_line(self):
        with mock.patch.object(hq, "status_line_model", wraps=hq.status_line_model) as read:
            found, st = self.run_snap("Small 4.6", {})
            read.assert_not_called()
            self.assertEqual(found, [])
            self.assertNotIn("model_seen", st["tasks"]["T7"])
            self.run_snap("Small 4.6", {"models": {"agent": "big"}})  # the same pane is read once a model is set
            read.assert_called()

    def test_prefixed_ids_and_older_advisor_versions(self):
        self.assertEqual(self.run_snap("Big 5.5", {"models": {"agent": "us.vendor.claude-big-5-5-v1"}})[0], [])
        self.settings(advisorModel="claude-adv-2-0")
        self.assertEqual(self.run_snap("Adv 1.5", self.ADV)[0], [])  # an older model of the advisor's family
        self.assertEqual(len(self.run_snap("Adv 2.0 (1M context)", self.ADV)[0]), 1)
        self.settings(advisorModel="adv")  # an alias carries no version: the family decides
        self.assertEqual(len(self.run_snap("Adv 1.5", self.ADV)[0]), 1)

    def test_only_a_bracket_followed_by_the_bar_is_a_status_line(self):
        self.assertIsNone(hq.status_line_model(["─" * 9, "❯ ", "─" * 9, "  [Small 4.6] done"]))
        self.assertEqual(hq.status_line_model(["─" * 9, "❯ ", "─" * 9, "  [Small 4.6] │ wt"]), "Small 4.6")

    def test_model_family_is_generic(self):
        for s, fam in (("claude-big-5-5", "big"), ("big[1m]", "big"), ("Big 5.5 (1M context)", "big"), ("", None)):
            self.assertEqual(hq.model_family(s), fam)


class SlashModel(AgentModelBase):
    def test_only_the_agent_model_may_be_typed(self):
        pol = {"models": {"agent": "big-1"}}
        self.assertIsNone(hq.slash_model_refusal("/model big-1", "term_1", pol))
        self.assertIsNone(hq.slash_model_refusal("/models are fun", "term_1", pol))
        self.assertIsNone(hq.slash_model_refusal("please check the model", "term_1", pol))
        for text in ("/model", "/model adv-2", "  /model 'small' (owner: “x”)"):
            self.assertIn("rewrites the login's global", hq.slash_model_refusal(text, "term_1", pol), text)
        self.assertIn("unset", hq.slash_model_refusal("/model big-1", "term_1", {}))

    def test_send_refuses_before_the_queue_even_with_force(self):
        args = SimpleNamespace(text="/model adv-2", terminal="term_1", owner_quote=None, force=True, queue=True,
                               interrupt=False, enter=True)
        buf = io.StringIO()
        with mock.patch.object(hq, "load_policy", return_value={"models": {"agent": "big-1"}}), \
                contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as e:
            hq.cmd_send(args)
        self.assertEqual(e.exception.code, 2)
        self.assertIn("/model adv-2", json.loads(buf.getvalue())["refused"])
        self.assertIn("refused", hq.ACTIONS_LOG.read_text())

    def test_do_send_refuses_on_every_typing_path(self):
        args = SimpleNamespace(text="/model adv-2", terminal="term_1", enter=True, interrupt=False, force=False,
                               reason=None)
        with mock.patch.object(hq, "load_policy", return_value={"models": {"agent": "big-1"}}), \
                mock.patch.object(hq, "locate", return_value=(None, None, None)), \
                mock.patch.object(hq, "LiveSource", lambda: Fixture(FIXTURE)):
            code, payload = hq.do_send(args)
        self.assertEqual(code, 2)
        self.assertIn("/model adv-2", payload["refused"])


class AdvisorSetting(AgentModelBase):
    def ctx(self, policy):
        return {**mon_ctx(), "policy": policy}

    def test_silent_with_the_switch_off(self):
        self.assertEqual(hq.check_advisor_setting(self.ctx({}))[0], [])

    def test_missing_alias_and_pinned(self):
        self.settings(model="x")
        found, _ = hq.check_advisor_setting(self.ctx(self.ADV))
        self.assertEqual([f["key"] for f in found], ["advisor_setting:missing"])
        self.assertEqual(found[0]["level"], "action")
        self.settings(advisorModel="adv")  # present, nothing pinned: fine
        self.assertEqual(hq.check_advisor_setting(self.ctx(self.ADV))[0], [])
        pol = {**self.ADV, "models": {"advisor": "claude-adv-2-0"}}
        found, upd = hq.check_advisor_setting(self.ctx(pol))
        self.assertEqual(len(found), 1)
        self.assertIn("not the pinned \"claude-adv-2-0\"", found[0]["text"])
        self.assertEqual(upd["want"], "claude-adv-2-0")
        self.settings(advisorModel="claude-adv-2-0")
        self.assertEqual(hq.check_advisor_setting(self.ctx(pol))[0], [])

    def test_an_unreadable_file_warns(self):
        (self.cfg / "settings.json").write_text("{not json")
        found, _ = hq.check_advisor_setting(self.ctx(self.ADV))
        self.assertEqual([f["key"] for f in found], ["advisor_setting:unreadable"])
        (self.cfg / "settings.json").unlink()
        self.assertIn("cannot be read", hq.check_advisor_setting(self.ctx(self.ADV))[0][0]["text"])

    def test_it_runs_daily(self):
        self.assertIn("advisor_setting", hq.MONITOR_DAILY)


class BatchWrites(TempState):
    """`hq.py batch --file F` runs a turn's writes in order, each as its own hq.py process, stops at the first
    refusal and prints every op's state; gates and refusals inside a batch are the bare command's."""

    def ops_file(self, body: str, name: str = "ops.txt") -> Path:
        p = self.tmp / name
        p.write_text(body)
        return p

    def run_batch(self, path: Path, run_op):
        buf = io.StringIO()
        code = 0
        with contextlib.redirect_stdout(buf):
            try:
                hq.cmd_batch(SimpleNamespace(file=str(path), cmd="batch"), run_op=run_op)
            except SystemExit as e:
                code = e.code
        return code, buf.getvalue()

    def test_parse(self):
        (self.tmp / "d.json").write_text("[]")
        ops, errs = hq.batch_parse(
            "# wake 12:00\n\nfollowup close --id 3 --note 'done in T5'\n"
            "python3 /opt/kit/skills/openhq/scripts/hq.py note --text \"a `b` $(c)\"\n"
            f"decision open < {self.tmp / 'd.json'}\nack\n")
        self.assertEqual(errs, [])
        self.assertEqual([(o["cmd"], o["op"]) for o in ops], [("followup", "close"), ("note", None),
                                                              ("decision", "open"), ("ack", None)])
        self.assertEqual(ops[1]["argv"], ["note", "--text", "a `b` $(c)"])  # no shell: backticks stay text
        self.assertEqual(ops[2]["stdin"], str(self.tmp / "d.json"))
        for bad in ("start --repo-id r --name x", "batch --file y", "auto-cleanup", "resume --task T1",
                    "snapshot --format cycle", "followup list", "decision open --text-file -",
                    "note --text x | tail", "ack > /dev/null", "'unclosed"):
            self.assertTrue(hq.batch_parse(bad + "\n")[1], bad)
        self.assertTrue(hq.batch_parse("ack\n" * (hq.BATCH_MAX_OPS + 1))[1])

    def test_every_batch_op_is_a_real_write(self):
        parser = hq.build_parser()
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        for cmd, ops in hq.BATCH_OPS.items():
            self.assertIn(cmd, sub.choices, cmd)
            self.assertIn(cmd, pipe_guard.WRITE, cmd)
            if ops:
                choices = next(a.choices for a in sub.choices[cmd]._actions if a.dest == "op")
                self.assertTrue(ops <= set(choices), cmd)
                self.assertTrue(ops <= (pipe_guard.WRITE[cmd] or set(choices)), cmd)

    def test_order_stop_and_states(self):
        calls = []

        def fake(op):
            calls.append(op["text"])
            if op["cmd"] == "send":
                return 2, '{"ok": false, "refused": "the pane is mid-turn: queue it (--queue)"}'
            return 0, '{"ok": true}'
        p = self.ops_file("note --text one\nfollowup close --id 3 --note done\n"
                          "send --terminal t1 --text hi --reason r\nnote --text two\nack\n")
        code, out = self.run_batch(p, fake)
        self.assertEqual(code, 2)
        self.assertEqual(calls, ["note --text one", "followup close --id 3 --note done",
                                 "send --terminal t1 --text hi --reason r"])  # in order, nothing after the refusal
        self.assertIn('"refused": "the pane is mid-turn: queue it (--queue)"', out)  # the refusal text, whole
        self.assertIn("batch: 2 of 5 applied; stopped at op 3 (refused)", out)
        for state, text in (("applied", "note --text one"), ("refused", "send --terminal t1"),
                            ("skipped", "note --text two"), ("skipped", "ack")):
            self.assertRegex(out, rf"\n  {state} +{re.escape(text)}")
        self.assertIn("never the applied ones", out)
        self.assertEqual((self.tmp / "ops.txt.rest").read_text(),
                         "send --terminal t1 --text hi --reason r\nnote --text two\nack\n")
        calls.clear()
        code, out = self.run_batch(self.ops_file("note --text one\nack\n", "ok.txt"), fake)
        self.assertEqual((code, calls), (0, ["note --text one", "ack"]))
        self.assertIn("batch: 2 of 2 applied", out)
        self.assertFalse((self.tmp / "ok.txt.rest").exists())

    def test_other_exits_stop_with_unknown_effect_and_are_never_offered_again(self):
        """A send's exit 1 may follow keystrokes that went out: only exit 2 or a JSON "refused" is `refused`;
        anything else is `stopped` and stays out of F.rest."""
        p = self.ops_file("send --terminal t --text hi --reason r\nack\n")
        for code_in, out_in in ((1, '{"ok": false, "delivered": "unknown"}'), (1, "ack: 2 due follow-up(s) are open"),
                                (1, "Traceback (most recent call last):\n  KeyError: 'x'"), (124, "killed")):
            code, out = self.run_batch(p, lambda op: (code_in, out_in))
            self.assertEqual(code, 1, out_in)
            self.assertIn("stopped at op 1 (stopped)", out)
            self.assertIn("never re-run it blind", out)
            self.assertEqual((self.tmp / "ops.txt.rest").read_text(), "ack\n")
        code, out = self.run_batch(p, lambda op: (1, '{"ok": false, "refused": "x"}'))
        self.assertEqual(code, 2)  # a JSON refusal is a refusal whatever the exit code
        code, out = self.run_batch(self.ops_file("send --terminal t --text hi --reason r\n", "one.txt"),
                                   lambda op: (1, "not delivered"))
        self.assertIn("Nothing else to re-run", out)
        self.assertFalse((self.tmp / "one.txt.rest").exists())  # no empty .rest to run by mistake

    def test_bad_args_anywhere_run_nothing(self):
        calls = []
        p = self.ops_file("note --text one\nfollowup close --note missing-id\n")  # main()'s check: close needs --id
        code, out = self.run_batch(p, lambda op: calls.append(op) or (0, ""))
        self.assertEqual((code, calls), (2, []))
        self.assertIn("nothing ran", out)
        self.assertIn("followup close/snooze needs --id", out)
        code, out = self.run_batch(self.ops_file("send --terminal t --reason r\n", "b.txt"),
                                   lambda op: calls.append(op) or (0, ""))
        self.assertEqual((code, calls), (2, []))
        self.assertIn("send needs --text", out)
        code, out = self.run_batch(self.ops_file("followup close --id\n", "c.txt"), lambda op: calls.append(op) or (0, ""))
        self.assertEqual((code, calls), (2, []))  # an argparse error, caught before anything runs

    def test_the_real_path_stops_where_the_bare_command_fails(self):
        """Each op is its own hq.py process on a throwaway state dir: the op before the failing one applied, the
        op after never ran, and a JSON stdin reaches its op through `< PATH`."""
        st = self.tmp / "sub"
        (st / "home").mkdir(parents=True)
        (st / "policy.toml").write_text("")
        env = {k: v for k, v in os.environ.items()
               if k not in ("ORCA_TERMINAL_HANDLE", "ORCA_PANE_KEY", "OPENHQ_DRY_RUN")}
        env.update(OPENHQ_STATE=str(st), OPENHQ_POLICY=str(st / "policy.toml"), OPENHQ_HOME=str(st / "home"))

        def hqrun(*argv):
            r = subprocess.run([sys.executable, str(hq.HQ_PY), *argv], env=env, capture_output=True, text=True,
                               timeout=120, stdin=subprocess.DEVNULL)
            return r.returncode, r.stdout + r.stderr

        def timeline():
            f = st / "timeline.jsonl"
            return [json.loads(x).get("text") for x in f.read_text().splitlines()] if f.exists() else []

        (st / "ops.txt").write_text("note --text 'before it'\nfollowup close --id 999 --note x\n"
                                    "note --text 'after it'\n")
        bare_code, bare_out = hqrun("followup", "close", "--id", "999", "--note", "x")
        self.assertNotEqual(bare_code, 0)
        code, out = hqrun("batch", "--file", str(st / "ops.txt"))
        self.assertEqual(code, 1, out)
        self.assertIn(bare_out.strip(), out)  # the bare command's own message, unshortened
        self.assertIn("stopped at op 2 (stopped)", out)
        self.assertIn("before it", timeline())
        self.assertNotIn("after it", timeline())
        # the pipe guard cannot see /model inside the file: the send op refuses it alone, as bare
        (st / "ops-model.txt").write_text("send --terminal term_nope --text '/model other' --enter --reason r\n"
                                          "note --text 'after model'\n")
        code, out = hqrun("batch", "--file", str(st / "ops-model.txt"))
        self.assertEqual(code, 2, out)
        self.assertIn("/model", out)
        self.assertIn("stopped at op 1 (refused)", out)
        self.assertNotIn("after model", timeline())
        (st / "d.json").write_text(json.dumps([{"summary": "batch stdin check", "proposal": "do nothing"}]))
        (st / "ops-stdin.txt").write_text(f"decision open < {st / 'd.json'}\n")
        code, out = hqrun("batch", "--file", str(st / "ops-stdin.txt"))
        self.assertEqual(code, 0, out)
        self.assertEqual([d.get("summary") for d in json.loads((st / "state.json").read_text())["decisions"].values()],
                         ["batch stdin check"])

    def test_pipe_guard_on_the_recipe(self):
        recipe = ("cat > /tmp/s/ops.txt <<'EOF'\nfollowup close --id 3 --note 'done in T5'\n"
                  "send --terminal t --text 'Owner says x' --reason r\nack\nEOF\n"
                  "python3 /opt/kit/skills/openhq/scripts/hq.py batch --file /tmp/s/ops.txt")
        self.assertIsNone(pipe_guard.refusal(recipe))
        self.assertIsNone(pipe_guard.subst_refusal(recipe))
        self.assertIsNotNone(pipe_guard.refusal(recipe + " | head -c 3000"))
        self.assertIsNotNone(pipe_guard.refusal(recipe + " 2>/dev/null"))
        self.assertIn("batch", pipe_guard.slow_refusal(recipe, None, False))  # default timeout: denied
        self.assertIsNone(pipe_guard.slow_refusal(recipe, 600000, False))
        self.assertIsNone(pipe_guard.subst_refusal(recipe.replace("'Owner says x'", "'a `b` $(c)'")))  # quoted: inert
        # the op lines carry no `hq.py`: a live backtick or $( anywhere in a batch command is refused
        for bad in (recipe.replace("<<'EOF'", "<<EOF").replace("'Owner says x'", '"x `gh pr list` y"'),
                    'echo "note --text `whoami`" > /tmp/o.txt && python3 hq.py batch --file /tmp/o.txt',
                    "python3 hq.py batch --file $(ls /tmp/o*.txt)"):
            self.assertIn("hq.py batch", pipe_guard.subst_refusal(bad) or "", bad)

    def test_show(self):
        st = {"tasks": {"T5": {"id": "T5", "status": "running", "handle": "term_1", "task": "x" * 500}},
              "followups": {"9": {"id": 9, "text": "check Y", "status": "open"}},
              "decisions": {"7": {"id": 7, "status": "open", "summary": "s"}},
              "holds": {"2": {"id": 2, "refs": ["T5"], "reason": "wait for the release"}},
              "waits": {"1": {"id": 1, "peer": "alice", "what": "the review"}}}
        with hq.locked_state() as cur:
            cur.update(st)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            hq.cmd_show(SimpleNamespace(refs=["T5", "F9", "7", "D8", "H2", "W1"], fields=None))
        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 6)
        self.assertIn('"reason": "wait for the release"', lines[4])
        self.assertIn('"peer": "alice"', lines[5])
        self.assertTrue(lines[0].startswith("T5: {") and len(lines[0]) < 400)  # long strings clipped
        self.assertIn('"text": "check Y"', lines[1])
        self.assertIn('"summary": "s"', lines[2])
        self.assertEqual(lines[3], "D8: not found")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            hq.cmd_show(SimpleNamespace(refs=["T5"], fields="handle,task,nope"))
        out = buf.getvalue()
        self.assertIn('"handle": "term_1"', out)
        self.assertIn("x" * 500, out)  # a named field prints whole
        self.assertIn("no field: nope", out)


class PipeGuardFixedCommand(unittest.TestCase):
    """The pipe deny ends with the exact command minus its hiding suffix: deletions only, inside the offending
    segment; ack, heredocs and anything doubtful keep the plain deny; the deny/allow set is unchanged."""

    def test_the_deny_carries_the_fixed_command_and_denies_the_same(self):
        H = "H=/opt/kit/skills/openhq/scripts/hq.py; "
        cases = {
            'python3 hq.py note "a | tail" 2>&1 | tail -3': 'python3 hq.py note "a | tail"',
            H + "python3 $H send --terminal t --text 1 >/dev/null && python3 $H snapshot | tail":
                H + "python3 $H send --terminal t --text 1 && python3 $H snapshot | tail",
            'python3 hq.py followup close --id 3 --note "x" 2>/dev/null; echo done':
                'python3 hq.py followup close --id 3 --note "x"; echo done',
        }
        for cmd, fixed in cases.items():
            self.assertIsNotNone(pipe_guard.refusal(cmd), cmd)
            self.assertEqual(pipe_guard.fixed_command(cmd), fixed)
            self.assertIn("\nFixed command (", pipe_guard.fix_text(cmd))
        for cmd in ("python3 hq.py ack --snapshot 1 | tail -2", "python3 hq.py note <<'E' | tail\nx\nE",
                    "python3 hq.py note x | tail " + "y" * 1600, "R=$(python3 hq.py note x 2>&1 | tail -5)",
                    "(python3 hq.py note x | tail -2)"):
            self.assertIsNone(pipe_guard.fixed_command(cmd), cmd)
            self.assertEqual(pipe_guard.fix_text(cmd), "")
        self.assertIn("timeout` parameter at 600000",
                      pipe_guard.fix_text("python3 hq.py batch --file /tmp/o.txt | tail"))
        start = pipe_guard.fix_text('python3 hq.py start --repo x --task "y" | tail')
        self.assertIn("with run_in_background: true", start)  # a foreground start is denied at any timeout
        self.assertNotIn("600000", start)
        self.assertEqual(pipe_guard.fix_text("python3 hq.py batch --file /tmp/o.txt | tail", None, True).count(
            "run_in_background"), 0)
        with mock.patch.object(pipe_guard, "refusal", return_value="still hidden"):  # the fix's own re-check fails
            self.assertIsNone(pipe_guard.fixed_command("python3 hq.py note x | tail"))
        with mock.patch.object(pipe_guard, "fixed_command", side_effect=RuntimeError):  # never fails open
            self.assertEqual(pipe_guard.fix_text("python3 hq.py note x | tail"), "")

    def test_main_appends_the_fix_to_the_pipe_deny(self):
        with tempfile.TemporaryDirectory() as d:
            payload = {"cwd": d, "tool_input": {"command": "python3 hq.py note --text x | tail -2"}}
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"OPENHQ_HOME": d, "CLAUDE_PROJECT_DIR": ""}), \
                    mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), contextlib.redirect_stdout(buf):
                pipe_guard.main()
            why = json.loads(buf.getvalue())["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertTrue(why.endswith("\npython3 hq.py note --text x"), why)


class PipeGuardSlashModel(unittest.TestCase):
    """The HQ Bash guard: `/model` reaches a pane only through hq.py send, and only as the policy's agent model."""

    def deny(self, command, agent="big-1"):
        with mock.patch.object(pipe_guard, "agent_model", return_value=agent):
            return pipe_guard.model_refusal(command)

    def test_hq_send_forms(self):
        for cmd in ('python3 ~/x/hq.py send --terminal t1 --text "/model adv-2"',
                    "python3 hq.py send --terminal t1 --text='/model'",
                    "Q=~/x/scripts/hq.py; python3 $Q send --terminal t1 --text \"/model small\"",
                    "python3 hq.py send --terminal t1 --text $'/model adv-2\\r'"):
            self.assertIn("refused", self.deny(cmd) or "", cmd)
        self.assertIsNone(self.deny('python3 hq.py send --terminal t1 --text "/model big-1"'))
        self.assertIn("unset", self.deny('python3 hq.py send --terminal t1 --text "/model big-1"', agent=None))

    def test_a_raw_orca_send_is_denied_outright(self):
        self.assertIn("Use `hq.py send`", self.deny('orca terminal send --terminal t1 --text "/model big-1"'))

    def test_other_text_passes_and_bad_quoting_fails_open(self):
        for cmd in ('python3 hq.py note --text "/model adv-2 was typed"', 'echo "/model x"',
                    'python3 hq.py send --terminal t1 --text "the /model picker"', 'python3 hq.py send --text "/model'):
            self.assertIsNone(self.deny(cmd), cmd)

    def test_it_reads_the_agent_model_from_the_home_policy(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(pipe_guard, "hq_home", lambda: Path(d)):
                self.assertIsNone(pipe_guard.agent_model())
                (Path(d) / "policy.toml").write_text('[models]\nagent = "big-1"\n')
                self.assertEqual(pipe_guard.agent_model(), "big-1")
                (Path(d) / "policy.toml").write_text("[models\n")
                self.assertIsNone(pipe_guard.agent_model())


class StartContext(StartBase):
    """[mcp], [mcp.connectors], [task_memory] and [skill_listing]: one generated --settings file per start, the plain
    deny file while none of them applies."""

    def setUp(self):
        super().setUp()
        self.cj = self.tmp / "claude.json"
        self.cj.write_text(json.dumps({"mcpServers": {"fff": {}, "docs": {}, "browser": {}},
                                       "claudeAiMcpEverConnected": ["claude.ai Sentry", "claude.ai Sentry (2)",
                                                                    "claude.ai Calendar", "not a connector"]}))
        self.mem = self.tmp / "mem"
        self.mem.mkdir()
        for p in (mock.patch.object(hq, "CLAUDE_JSON", self.cj), mock.patch.object(hq, "HQ_MEMORY_DIR", self.mem)):
            p.start()
            self.addCleanup(p.stop)

    def settings_of(self, out):
        cmd = out["would_run"][-1]
        typed = cmd[cmd.index("--command") + 1]
        path = shlex.split(typed)[shlex.split(typed).index("--settings") + 1]
        return Path(path), json.loads(Path(path).read_text())

    def repo(self):
        return self.wt["repo"]

    def test_no_table_types_the_plain_deny_file(self):
        path, _ = self.settings_of(self.start())
        self.assertEqual(path, hq.SCOUT_DENY)
        self.assertNotIn("mcp", json.loads(hq.STATE_FILE.read_text())["tasks"].popitem()[1])
        path, _ = self.settings_of(self.start(policy={"mcp": {"plugins": {"browser": "browser@market"}}}, title="b"))
        self.assertEqual(path, hq.SCOUT_DENY)  # [mcp] without enabled = true: no limit

    def test_servers_and_plugins_off_unless_listed(self):
        pol = {"mcp": {"enabled": True, "default": ["fff"], "plugins": {"browser": "browser@market",
                                                                       "chat": "chat@market"},
                       "repo": {self.repo(): ["chat"]}}}
        out = self.start(policy=pol)
        path, data = self.settings_of(out)
        self.assertEqual(path.parent, self.tmp / "mcp")
        self.assertEqual(sorted(d["serverName"] for d in data["deniedMcpServers"]), ["browser", "docs"])
        self.assertEqual(data["enabledPlugins"], {"browser@market": False})  # chat is listed for this repo
        self.assertEqual(data["permissions"], json.loads(hq.SCOUT_DENY.read_text())["permissions"])  # the guard stays
        t = json.loads(hq.STATE_FILE.read_text())["tasks"][out["task"]]
        self.assertEqual(t["mcp"]["plugins_off"], ["browser@market"])

    def test_connectors_kill_switch_keep_and_star(self):
        _, data = self.settings_of(self.start(policy={"mcp": {"connectors": {"default": []}}}))
        self.assertEqual(data["env"][hq.CLAUDEAI_KILL_ENV], "false")
        self.assertNotIn("deniedMcpServers", data)
        _, data = self.settings_of(self.start(policy={"mcp": {"connectors": {self.repo(): ["Sentry"]}}}, title="k"))
        self.assertEqual([d["serverName"] for d in data["deniedMcpServers"]], ["claude.ai Calendar"])
        self.assertNotIn("env", data)
        _, data = self.settings_of(self.start(policy={"mcp": {"connectors": {self.repo(): ["Sentry"]},
                                                              "known_connectors": ["Drive"]}}, title="n"))
        self.assertEqual([d["serverName"] for d in data["deniedMcpServers"]], ["claude.ai Calendar", "claude.ai Drive"])
        path, _ = self.settings_of(self.start(policy={"mcp": {"connectors": {"default": ["*"]}}}, title="s"))
        self.assertEqual(path, hq.SCOUT_DENY)

    def test_task_memory_off_writes_the_memory_file_the_brief_names(self):
        (self.mem / "MEMORY.md").write_text(
            "# Memory\n- [Always](always-rule.md) — first line\n- [Tool](tool-x.md) — how\n"
            "- [Always again](always-rule.md) — second line\n- [Tool](tool-x.md) — twice\n- [Old](old.md) — x\n"
            "- [Always as pointer](always-rule) — third\n")
        pol = {"task_memory": {"repos": [self.repo()], "rules": ["always-rule"]}}
        out = self.start(policy=pol)
        _, data = self.settings_of(out)
        self.assertIs(data["autoMemoryEnabled"], False)
        mem_file = self.tmp / "briefs" / f"{out['task']}-memory.md"
        self.assertIn(hq.tilde(mem_file), (self.tmp / "briefs" / f"{out['task']}.md").read_text())
        block = mem_file.read_text()
        self.assertEqual(block.count("always-rule"), 1)  # listed three times, rendered once, as its first line
        self.assertIn("- [Always](always-rule.md) — first line", block)
        self.assertIn("tool-x, old.", block)
        self.assertEqual(block.count("tool-x"), 1)
        out = self.start(policy={"task_memory": {"repos": ["other"]}}, title="o")
        self.assertFalse((self.tmp / "briefs" / f"{out['task']}-memory.md").exists())

    def test_an_unreadable_index_still_names_the_dir(self):
        self.assertIn("could not be read", hq.task_memory_brief({}))

    def test_skill_listing(self):
        pol = {"skill_listing": {"repos": ["*"], "budget_chars": 15000, "max_desc_chars": 250,
                                 "name_only": ["big-skill"]}}
        _, data = self.settings_of(self.start(policy=pol))
        self.assertEqual(data["env"][hq.SKILL_BUDGET_ENV], "15000")
        self.assertEqual(data["skillListingMaxDescChars"], 250)
        self.assertEqual(data["skillOverrides"], {"big-skill": "name-only"})
        path, _ = self.settings_of(self.start(policy={"skill_listing": {**pol["skill_listing"],
                                                                         "skip": [self.repo()]}}, title="s"))
        self.assertEqual(path, hq.SCOUT_DENY)

    def test_the_file_is_named_by_its_content(self):
        a, _ = self.settings_of(self.start(policy={"mcp": {"connectors": {"default": []}}}))
        b, _ = self.settings_of(self.start(policy={"mcp": {"connectors": {"default": []}}}, title="b"))
        c, _ = self.settings_of(self.start(policy={"mcp": {"connectors": {"default": ["Sentry"]}}}, title="c"))
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertTrue(a.is_file() and c.is_file())  # a task started on a keeps its file

    def test_policy_types(self):
        self.assertTrue(hq.policy_problems({"mcp": {"enabled": "yes"}}))
        self.assertTrue(hq.policy_problems({"task_memory": {"repos": "web"}}))
        self.assertTrue(hq.policy_problems({"skill_listing": {"budget_chars": "15k"}}))
        self.assertTrue(hq.policy_problems({"mcp": {"connectors": {"default": "Sentry"}}}))
        self.assertTrue(hq.policy_problems({"mcp": {"connectors": "Sentry"}}))
        self.assertTrue(hq.policy_problems({"mcp": {"repo": {"web-app": "x"}}}))
        self.assertTrue(hq.policy_problems({"mcp": {"plugins": {"browser": ["x"]}}}))
        self.assertTrue(hq.policy_problems({"mcp": {"known_connectors": "Calendar"}}))
        self.assertEqual(hq.policy_problems({"mcp": {"enabled": True, "default": ["fff"], "repo": {"a": ["x"]},
                                                     "connectors": {"default": []}, "plugins": {"b": "b@m"},
                                                     "known_connectors": ["Calendar"]},
                                             "task_memory": {"repos": ["a"]},
                                             "skill_listing": {"repos": ["*"], "budget_chars": 9000}}), [])


class WatcherFirstPoll(TempState):
    """`watch.last_poll_ms` is shared: right after an HQ turn it still holds the previous watcher's poll. A watcher
    parked seconds ago is judged from its own record, the tick judges after its Orca calls and once more before the
    SIGTERM, and the parked watcher records its steps (watch.step, stuck_step, fatal, prev_no_poll)."""

    PID = 4711

    def tick(self, kills, sends, rows, terminals=None, strays=None, exits=False):
        src = SimpleNamespace(terminals=terminals or (lambda: [{"handle": "term_hq", "connected": True,
                                                               "writable": True}]), worktrees=lambda: [])
        with mock.patch.object(hq, "locate", lambda h: (None, None, None)), \
                mock.patch.object(hq, "stray_watchers", strays or (lambda keep, min_age_s=60: [])), \
                mock.patch.object(hq, "code_stamp", return_value="s1"), \
                mock.patch.object(hq, "log_action", rows.append), mock.patch("sys.stdout", io.StringIO()):
            try:
                hq.cmd_watchdog(SimpleNamespace(dry_run=False), src=src, alive=lambda pid: pid == self.PID,
                                kill=lambda pid, sig: kills.append((pid, sig)),
                                send=lambda a: sends.append(a.text) or (0, {"ok": True}))
            except SystemExit:
                return True
        return False

    def tearDown(self):
        hq._clock["now"] = None
        hq.watch_guard_stop()
        super().tearDown()

    def test_a_watcher_parked_after_a_long_turn_is_judged_from_its_own_start(self):
        now = NOW  # the last poll (previous watcher) 70 min old, this watcher recorded 19 s ago, alive
        st = {"watch": {"on": True, "last_poll_ms": now - 70 * 60_000,
                        "watcher": {"pid": self.PID, "stamp": "s1", "started_ms": now - 19_000,
                                    "recorded_ms": now - 19_000, "deadline_ms": now + 7 * 3_600_000}},
              "hq_context": {"ms": now - 20_000}}
        alive = lambda pid: pid == self.PID  # noqa: E731
        a = hq.watchdog_assess(st, now, "s1", 0, alive=alive)
        self.assertEqual((a["problems"], a["kill"], a["no_first_poll"]), ([], None, None))
        # still no poll 11 min after its start: wedged before its first poll, named as such, with its step
        later = now + 11 * 60_000
        step = {"pid": self.PID, "step": "collect", "since_ms": later - 95_000, "polls": 0}
        a = hq.watchdog_assess(st, later, "s1", 0, alive=alive, step=step)
        self.assertEqual((a["kill"], a["no_first_poll"]), (self.PID, self.PID))
        self.assertIn(f"watcher pid {self.PID} has not polled since its start at", a["problems"][0])
        self.assertIn("step collect for 95 s, 0 polls", a["problems"][0])
        # a watcher that did poll keeps the old wording (and the old 10-min rule)
        st["watch"]["last_poll_ms"] = now - 5_000
        a = hq.watchdog_assess(st, later, "s1", 0, alive=alive)
        self.assertEqual((a["kill"], a["no_first_poll"]), (self.PID, None))
        self.assertIn(f"watcher pid {self.PID} has not polled for 11 min", a["problems"][0])

    def test_the_tick_judges_after_the_orca_calls_and_spares_a_watcher_that_polled_meanwhile(self):
        hq._clock["now"] = NOW
        hq.STATE_FILE.write_text(json.dumps({
            "watch": {"on": True, "last_poll_ms": NOW - 11 * 60_000,
                      "watcher": {"pid": self.PID, "stamp": "s1", "recorded_ms": NOW - 11 * 60_000 - 5_000,
                                  "deadline_ms": NOW + 3_600_000}},
            "hq_context": {"ms": NOW - 11 * 60_000 - 6_000, "handle": "term_hq"}}))

        def slow_orca():  # the watcher's poll lands while the tick waits on the Orca CLI
            hq._clock["now"] = NOW + 30_000
            with hq.locked_state() as s2:
                s2["watch"]["last_poll_ms"] = hq.now_ms()
            return [{"handle": "term_hq", "connected": True, "writable": True}]

        kills, sends, rows = [], [], []
        self.assertFalse(self.tick(kills, sends, rows, terminals=slow_orca))  # healthy: returns, no exit
        self.assertEqual((kills, sends), ([], []))

    def test_a_poll_between_the_judgement_and_the_kill_spares_the_watcher(self):
        hq._clock["now"] = NOW
        hq.STATE_FILE.write_text(json.dumps({
            "watch": {"on": True, "last_poll_ms": NOW - 12 * 60_000,
                      "watcher": {"pid": self.PID, "stamp": "s1", "recorded_ms": NOW - 30 * 60_000,
                                  "deadline_ms": NOW + 3_600_000}},
            "hq_context": {"ms": NOW - 40 * 60_000, "handle": "term_hq"}}))
        calls = []

        def strays(keep, min_age_s=60):  # `ps` runs after the judgement: the watcher polls right then
            calls.append(keep)
            if len(calls) == 1:
                with hq.locked_state() as s2:
                    s2["watch"]["last_poll_ms"] = hq.now_ms()
            return []

        kills, sends, rows = [], [], []
        self.tick(kills, sends, rows, strays=strays)
        self.assertEqual((kills, sends), ([], []))
        self.assertEqual(calls, [None, self.PID])  # judged again on the fresh state, the watcher kept

    def test_a_watcher_wedged_before_its_first_poll_is_logged_killed_and_hq_woken(self):
        hq._clock["now"] = NOW
        rec = NOW - 12 * 60_000
        transcript = self.tmp / "hq.jsonl"
        transcript.write_text("{}\n")
        os.utime(transcript, ((rec + 3_000) / 1000, (rec + 3_000) / 1000))  # the Stop's own trailing write
        hq.STATE_FILE.write_text(json.dumps({
            "watch": {"on": True, "last_poll_ms": NOW - 80 * 60_000,
                      "watcher": {"pid": self.PID, "stamp": "s1", "recorded_ms": rec, "deadline_ms": NOW + 3_600_000}},
            "hq_context": {"ms": rec - 1_000, "handle": "term_hq", "transcript": str(transcript)}}))
        (self.tmp / hq.WATCH_STEP_FILE).write_text(json.dumps(
            {"pid": self.PID, "step": "collect", "since_ms": rec + 2_000, "polls": 0}))
        kills, sends, rows = [], [], []
        self.assertTrue(self.tick(kills, sends, rows))
        self.assertEqual(kills, [(self.PID, 15)])
        det = next(r for r in rows if r.get("no_first_poll"))
        self.assertEqual((det["action"], det["no_first_poll"], det["recorded_ms"], det["min"], det["step"]["step"]),
                         ("watch", self.PID, rec, 12, "collect"))
        # the turn that parked it has ended: the wake goes out, not refused as «turn in progress»
        self.assertEqual(len(sends), 1)
        self.assertIn("has not polled since its start", sends[0])

    def test_the_next_watcher_logs_one_that_died_unseen_before_its_first_poll(self):
        (self.tmp / hq.WATCH_STEP_FILE).write_text(json.dumps({"pid": self.PID, "step": "collect", "since_ms": 5}))
        rows = []
        with mock.patch.object(hq, "log_action", rows.append):
            prev = {"pid": self.PID, "recorded_ms": NOW - 60_000}
            self.assertTrue(hq.watch_prev_check(prev, NOW - 70 * 60_000, hq.watch_step_read()))
            self.assertFalse(hq.watch_prev_check(prev, NOW - 1_000, {}))  # it polled
            self.assertFalse(hq.watch_prev_check({**prev, "ended_ms": NOW}, 0, {}))  # it delivered a wake
            self.assertFalse(hq.watch_prev_check({**prev, "pid": os.getpid()}, 0, {}))  # a re-exec of this one
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["prev_no_poll"], rows[0]["prev_step"], rows[0]["pid"]),
                         (self.PID, "collect", os.getpid()))

    def test_the_parked_watcher_records_its_steps_and_logs_a_stuck_step_and_its_death(self):
        before = signal.getsignal(signal.SIGTERM)
        rows = []
        with mock.patch.object(hq, "log_action", rows.append):
            hq.watch_guard_start(stuck_s=0, tick_s=0.01)
            try:
                hq.watch_step("collect")
                rec = hq.watch_step_read()
                self.assertEqual((rec["pid"], rec["step"], rec["polls"]), (os.getpid(), "collect", 0))
                deadline = time.time() + 2
                while not any(r.get("stuck_step") for r in rows) and time.time() < deadline:
                    time.sleep(0.02)
                stuck = next(r for r in rows if r.get("stuck_step"))
                self.assertEqual((stuck["action"], stuck["stuck_step"], stuck["pid"]),
                                 ("watch", "collect", os.getpid()))
                hq.watch_step("poll_after", poll_done=True)
                self.assertEqual(hq.watch_step_read()["polls"], 1)
                handler = signal.getsignal(signal.SIGTERM)
                with mock.patch.object(hq.os, "_exit", side_effect=SystemExit) as ex, self.assertRaises(SystemExit):
                    handler(signal.SIGTERM, None)
                ex.assert_called_once_with(128 + signal.SIGTERM)
                fatal = next(r for r in rows if r.get("fatal"))
                self.assertEqual((fatal["fatal"], fatal["step"], fatal["polls"]), ("SIGTERM", "poll_after", 1))
            finally:
                hq.watch_guard_stop()
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)  # the default comes back after the park
        hq.watch_step("collect")  # outside a park: nothing is written
        self.assertEqual(hq.watch_step_read()["step"], "poll_after")

    def test_a_local_schedule_step_is_spared_for_the_run_s_own_stale_age(self):
        rows = []
        with mock.patch.object(hq, "log_action", rows.append):
            hq.watch_guard_start(stuck_s=0, tick_s=0.01)
            try:
                hq.watch_step("local_schedules")
                time.sleep(0.2)
            finally:
                hq.watch_guard_stop()
        self.assertEqual([r for r in rows if r.get("stuck_step")], [])

    def test_a_stopped_guard_logs_nothing_after_its_sleep(self):
        """The stuck thread must not log through whatever log_action is current after its park ended."""
        rows = []
        with mock.patch.object(hq, "log_action", rows.append):
            hq.watch_guard_start(stuck_s=0, tick_s=0.2)
            hq.watch_step("collect")
            hq.watch_guard_stop()
            hq.watch_guard_start(stuck_s=3600, tick_s=0.05)  # the next park: the old thread is not its thread
            hq.watch_step("collect")
            time.sleep(0.5)
            hq.watch_guard_stop()
        self.assertEqual([r for r in rows if r.get("stuck_step")], [])

    def test_park_logs_a_fatal_row_when_the_loop_raises(self):
        lock = hq.take_watch_lock()
        rows = []
        try:
            with mock.patch.object(hq, "watch_loop", side_effect=RuntimeError("boom")), \
                    mock.patch.object(hq, "log_action", rows.append), \
                    mock.patch.object(hq, "code_stamp", return_value="s1"), self.assertRaises(RuntimeError):
                hq.park(SimpleNamespace(max_minutes=470), lock, {"session": "s", "deadline": time.time() + 60})
        finally:
            lock.close()
        fatal = next(r for r in rows if r.get("fatal"))
        self.assertEqual((fatal["action"], fatal["fatal"], fatal["step"]), ("watch", "RuntimeError: boom", "start"))
        self.assertFalse(hq._WATCH_STEP.get("on"))

    def test_a_dry_run_shows_no_desktop_notification(self):
        with mock.patch.object(hq, "DRY_RUN", True), mock.patch.object(hq, "run") as run:
            hq.notify("t", "b")
        run.assert_not_called()


class DeadWatcher(TempState):
    """A watcher that died without ending (SIGTERM with the HQ process) and a Stop hook that dies before its first
    line (a hook interpreter too old to run hq.py) leave HQ looking mid-turn forever: the dead-pid check runs only
    while HQ is idle, so the watchdog said ok for hours. Detection lines report it; a hand watch takes the slot."""

    PID = 5150

    def incident(self, now):
        t0 = now - 5 * 3_600_000  # the watcher parked by the last Stop that ran
        state = {"watch": {"on": True, "interval": 120, "last_poll_ms": t0 + 5 * 60_000,
                           "watcher": {"pid": self.PID, "stamp": "s", "session": "sess1", "started_ms": t0,
                                       "recorded_ms": t0, "deadline_ms": t0 + 470 * 60_000}},
                 "hq_context": {"ms": t0 - 1000, "transcript": "/nonexistent"}}
        step = {"pid": self.PID, "step": "collect", "since_ms": t0 + 9 * 60_000, "polls": 3, "started_ms": t0}
        return state, step

    def test_dead_lock_pid_stale_step_and_endless_turn_are_problems(self):
        now = NOW
        state, step = self.incident(now)
        act = hq.hq_activity(state, now, transcript_mtime_ms=now - 60_000)  # HQ keeps writing: «mid-turn»
        self.assertTrue(act["active"])
        dead = lambda pid: False  # noqa: E731
        a = hq.watchdog_assess(state, now, "s", 0, alive=dead, activity=act, step=step,
                               lock_pid=self.PID, lock_alive=dead)
        self.assertTrue(a["busy"])
        self.assertEqual(len(a["problems"]), 3, a["problems"])
        self.assertTrue(a["problems"][0].startswith(f"the watcher in watch.lock (pid {self.PID}) is dead and never"))
        self.assertIn("step collect", a["problems"][0])
        self.assertTrue(a["problems"][1].startswith(f"watch.step of pid {self.PID} is stale: step collect"))
        self.assertIn("bound 12 min", a["problems"][1])  # interval 120 s + WATCHDOG_POLL_STALE_MIN
        self.assertTrue(a["problems"][2].startswith("HQ looks mid-turn for 300 min"))
        self.assertIsNone(a["kill"])  # detection only: never a kill
        self.assertEqual(a["detect_only"], a["problems"])
        # idle (no transcript write for 30 min): the old line names it, (a) does not repeat it
        idle = hq.hq_activity(state, now, transcript_mtime_ms=now - 40 * 60_000)
        a = hq.watchdog_assess(state, now, "s", 0, alive=dead, activity=idle, step=step, lock_pid=self.PID,
                               lock_alive=dead)
        self.assertTrue(a["problems"][0].startswith(f"no live watcher (pid {self.PID} gone"), a["problems"])
        self.assertFalse(any(p.startswith("the watcher in watch.lock") for p in a["problems"]))
        # a hand `hq.py watch` without the slot polls and delivers the wakes: only (c) stays, naming the Stop hook
        state["watch"]["last_poll_ms"] = now - 60_000
        a = hq.watchdog_assess(state, now, "s", 0, alive=dead, activity=act, step=step, lock_pid=self.PID,
                               lock_alive=dead)
        self.assertEqual([p[:19] for p in a["problems"]], ["HQ looks mid-turn f"])

    def test_a_clean_end_and_a_short_turn_stay_quiet(self):
        """By design a watcher that delivered a wake is dead (ended_ms) and its step is old during HQ's turn."""
        now = NOW
        state, step = self.incident(now)
        state["watch"]["watcher"].update(ended_ms=now - 40 * 60_000, ended="fresh")
        state["hq_context"]["ms"] = now - 41 * 60_000
        act = hq.hq_activity(state, now, transcript_mtime_ms=now - 60_000)
        dead = lambda pid: False  # noqa: E731
        a = hq.watchdog_assess(state, now, "s", 0, alive=dead, activity=act, step=step, lock_pid=self.PID,
                               lock_alive=dead)
        self.assertEqual(a["problems"], [])
        # a dead, never-ended watcher whose last sign is younger than WATCHDOG_PENDING_MIN: its turn may end soon
        state, step = self.incident(now)
        for k in ("started_ms", "recorded_ms"):
            state["watch"]["watcher"][k] = now - 10 * 60_000
        state["hq_context"]["ms"] = now - 11 * 60_000
        step.update(since_ms=now - 9 * 60_000, step="sleep")
        act = hq.hq_activity(state, now, transcript_mtime_ms=now - 60_000)
        a = hq.watchdog_assess(state, now, "s", 0, alive=dead, activity=act, step=step, lock_pid=self.PID,
                               lock_alive=dead)
        self.assertEqual(a["problems"], [])

    def test_turn_bound_and_a_live_hand_watcher_in_the_lock(self):
        now = NOW
        state, step = self.incident(now)
        live_hand = lambda pid: pid == 999  # noqa: E731  the hand `hq.py watch` holds the slot and polls
        state["watch"]["last_poll_ms"] = now - 60_000
        for mins, lines in ((119, 0), (121, 1)):
            state["hq_context"]["ms"] = now - mins * 60_000
            act = hq.hq_activity(state, now, transcript_mtime_ms=now - 60_000)
            a = hq.watchdog_assess(state, now, "s", 0, alive=lambda pid: False, activity=act, step=step,
                                   lock_pid=999, lock_alive=live_hand)
            self.assertEqual(len(a["problems"]), lines, (mins, a["problems"]))  # never (a) or (b) for the dead one
        self.assertTrue(a["problems"][0].startswith("HQ looks mid-turn for 121 min"))

    def test_a_hand_watch_that_died_is_reported_from_its_lock_line(self):
        now = NOW
        state, step = self.incident(now)
        state["watch"]["watcher"].update(ended_ms=now - 60 * 60_000, ended="fresh")  # the Stop watcher ended cleanly
        act = hq.hq_activity(state, now, transcript_mtime_ms=now - 60_000)
        dead = lambda pid: False  # noqa: E731
        a = hq.watchdog_assess(state, now, "s", 0, alive=dead, activity=act, step=step, lock_pid=555,
                               lock_alive=dead, lock_ms=now - 50 * 60_000)
        self.assertTrue(a["problems"][0].startswith("the watcher in watch.lock (pid 555) is dead"), a["problems"])

    def test_pid_checks_match_exact_argv_tokens(self):
        cases = {"/usr/local/bin/python3 /h/.claude/skills/openhq/scripts/hq.py watch --interval 60": True,
                 "python3 /h/.claude/skills/openhq/scripts/hq.py hook-stop": True,
                 "python3 /h/.claude/skills/openhq/scripts/hq.py watchdog": False,
                 "python3 /h/.claude/skills/openhq/scripts/hq.py watch-mode on": False,
                 "/usr/bin/vim watch": False}
        for cmd, want in cases.items():
            with mock.patch.object(hq, "run", return_value=(0, cmd + "\n", "")):
                self.assertEqual(hq.pid_runs_hq_watch(4242), want, cmd)
        with mock.patch.object(hq, "run", return_value=(1, "", "")):
            self.assertFalse(hq.pid_runs_hq_watch(4242))
        (hq.STATE_DIR / "watch.lock").write_text(f"{self.PID} sess1\n")
        self.assertEqual(hq.watch_lock_pid(), self.PID)
        (hq.STATE_DIR / "watch.lock").write_text("")
        self.assertIsNone(hq.watch_lock_pid())

    def test_stale_lock_of_a_dead_pid_never_blocks_and_a_live_holder_is_respected(self):
        path = hq.STATE_DIR / "watch.lock"
        path.write_text(f"{self.PID} sess1\n")  # a dead watcher's line: its pid is gone, nobody holds the flock
        lock = hq.take_watch_lock()
        self.assertIsNotNone(lock)  # the next Stop parks
        lock.close()
        holder = subprocess.Popen(  # a dummy live watcher: holds the flock like a parked one
            [sys.executable, "-c", "import fcntl,sys,time; f=open(sys.argv[1],'a+'); fcntl.flock(f, fcntl.LOCK_EX);"
             " print('held', flush=True); time.sleep(60)", str(path)], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            self.assertIsNone(hq.take_watch_lock())  # a Stop copy exits: no second watcher
            out = []
            with mock.patch.object(hq, "watch_loop", side_effect=AssertionError("second watcher")), \
                    mock.patch("builtins.print", out.append), \
                    mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(hq.HQ_HOME), "ORCA_TERMINAL_HANDLE": ""}):
                hq.cmd_watch(SimpleNamespace(max_minutes=1, interval=60, min_priority=2, no_notify=True))
            self.assertIn("not starting a second one", out[-1])
        finally:
            holder.kill()
            holder.wait()
            holder.stdout.close()
        lock = hq.take_watch_lock()  # the holder died: the kernel dropped its flock
        self.assertIsNotNone(lock)
        lock.close()

    def test_a_hand_watch_takes_the_slot_only_in_hq_s_own_session(self):
        seen = []

        def loop(*a, **kw):
            seen.append((hq.take_watch_lock(), (hq.STATE_DIR / "watch.lock").read_text()))
            return "quiet", {}

        args = SimpleNamespace(max_minutes=1, interval=60, min_priority=2, no_notify=True)
        with mock.patch.object(hq, "watch_loop", loop), mock.patch("builtins.print"), \
                mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(hq.HQ_HOME), "ORCA_TERMINAL_HANDLE": "term_hq"}):
            hq.cmd_watch(args)
        self.assertEqual(seen, [(None, f"{os.getpid()} watch\n")])
        self.assertEqual((hq.STATE_DIR / "watch.lock").read_text(), "")  # a clean end empties the line
        lock = hq.take_watch_lock()  # released at its end
        self.assertIsNotNone(lock)
        lock.close()
        # any other session (another cwd, or a task's terminal in the HQ home) never takes HQ's slot
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T9": {"handle": "term_task"}}}))
        for env in ({"CLAUDE_PROJECT_DIR": str(self.tmp)},
                    {"CLAUDE_PROJECT_DIR": str(hq.HQ_HOME), "ORCA_TERMINAL_HANDLE": "term_task"}):
            seen.clear()
            with mock.patch.object(hq, "watch_loop", loop), mock.patch("builtins.print"), \
                    mock.patch.dict(os.environ, env):
                hq.cmd_watch(args)
            self.assertIsNotNone(seen[0][0], env)  # the slot stayed free for HQ's Stop
            seen[0][0].close()

    def test_tick_with_only_detection_lines_reports_and_keeps_relays_flowing(self):
        now = NOW
        state, step = self.incident(now)
        tr = self.tmp / "hq.jsonl"
        tr.write_text("{}\n")
        os.utime(tr, (now / 1000 - 60, now / 1000 - 60))
        state["hq_context"]["transcript"] = str(tr)
        hq.STATE_FILE.write_text(json.dumps(state))
        (hq.STATE_DIR / "watch.lock").write_text(f"{self.PID} sess1\n")
        (hq.STATE_DIR / hq.WATCH_STEP_FILE).write_text(json.dumps(step) + "\n")
        hq._clock["now"] = now
        relays, out, rows = [], io.StringIO(), []
        try:
            with mock.patch.object(hq, "pid_runs_hq_watch", lambda pid: False), \
                    mock.patch.object(hq, "stray_watchers", lambda *a, **k: []), \
                    mock.patch.object(hq, "watchdog_relay_pass", lambda *a, **k: relays.append(1) or []), \
                    mock.patch.object(hq, "log_action", rows.append), mock.patch("sys.stdout", out), \
                    self.assertRaises(SystemExit):
                hq.cmd_watchdog(SimpleNamespace(dry_run=False),
                                src=SimpleNamespace(terminals=lambda: [], worktrees=lambda: []),
                                alive=lambda pid: False, kill=lambda pid, sig: self.fail("detection never kills"),
                                send=lambda a: self.fail("no wake without an HQ terminal"))
        finally:
            hq._clock["now"] = None
        res = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual((res["ok"], res["hq_turn_active"], len(res["problems"]), res["killed"]), (False, True, 3, []))
        self.assertEqual(relays, [1])  # the relay pass ran although the tick is not ok
        self.assertEqual(rows[-1]["action"], "watchdog")


class WatchdogSlots(TempState):
    """Orca may close an idle HQ chat, and its Stop-hook watcher dies with the claude process: nothing parks a new
    one until HQ's next turn. With no live watcher, the watchdog fires the due slots itself (the same claims under the
    state lock, so a later watcher never runs a slot twice); an in-process local check waits for the next watcher."""

    LOCAL = {"name": "pulse-check", "cron": "7 9-19 * * 1-5", "local": True, "prompt": "pulse", "max_late_h": 3}
    PLAIN = {"name": "brief", "cron": "7 9-19 * * 1-5", "prompt": "the cycle"}

    def setUp(self):
        super().setUp()
        self.spawned, self.alive = [], set()
        for p in (mock.patch.object(hq, "SCHEDULES", [SWEEP_SC, self.LOCAL, self.PLAIN]),
                  mock.patch.object(hq, "DRY_RUN", False), mock.patch.object(hq, "SWEEP_CWD", self.tmp / "sweep"),
                  mock.patch.object(hq, "pid_runs_watcher", lambda pid: pid in self.alive),
                  mock.patch.object(hq, "pid_runs_hq_watch", lambda pid: pid in self.alive),
                  mock.patch.object(hq, "watch_lock_pid", lambda: None)):
            p.start()
            self.patches.append(p)
        self.at = local_ms(2026, 10, 23, 10, 20)  # the 10:07 slots are due
        hq._clock["now"] = self.at

    def tearDown(self):
        hq._clock["now"] = None
        super().tearDown()

    def popen(self, cmd, **kw):
        self.spawned.append(cmd)
        return mock.Mock(pid=5000 + len(self.spawned))

    def seed(self, last_poll_min=40):
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": self.at - 86_400_000, "schedules": {
            n: {"last_slot": "2026-10-23T09:07", "fired": "2026-10-23T09:07", "done_slot": "2026-10-23T09:07"}
            for n in ("github-sweep", "pulse-check", "brief")}, "watch": {
            "on": True, "last_poll_ms": self.at - last_poll_min * 60_000,
            "watcher": {"pid": 4242, "recorded_ms": self.at - 60 * 60_000}}}))

    def test_a_due_slot_fires_once_and_a_later_watcher_never_runs_it_again(self):
        self.seed()
        self.alive = {4242}  # a live watcher does this itself: the watchdog stays out
        self.assertIsNone(_REAL_WATCHDOG_SLOTS(self.at, popen=self.popen))
        self.alive = set()
        with mock.patch.object(hq, "log_action"):
            res = _REAL_WATCHDOG_SLOTS(self.at, popen=self.popen)
        self.assertEqual([c[c.index("--name") + 1:c.index("--name") + 4:2] for c in self.spawned],
                         [["github-sweep", "2026-10-23T10:07"]])
        self.assertEqual((res["fired"], res["started"]),
                         (["brief", "github-sweep", "pulse-check"], ["github-sweep 2026-10-23T10:07 running"]))
        state = hq.load_state()
        self.assertEqual(state["schedule_runs"]["github-sweep"]["status"], "running")
        self.assertNotIn("pulse-check", state["schedule_runs"])  # in-process: left to the next live watcher
        items, _ = hq.schedule_items(state, self.at)
        self.assertEqual([i["name"] for i in items], ["brief"])  # the plain slot's item is in the next snapshot
        with mock.patch.object(hq, "log_action"):
            _REAL_WATCHDOG_SLOTS(self.at + 5 * 60_000, popen=self.popen)  # the next tick: claimed, nothing new
        self.assertEqual(len(self.spawned), 1)
        # HQ comes back and its Stop parks a watcher: its poll fires nothing new and starts nothing for this slot
        with hq.locked_state() as st, mock.patch.object(hq, "log_action"):
            _, upd = hq.schedule_items(st, self.at + 6 * 60_000)
            hq.merge_schedule_updates(st, upd)
            hq.launch_schedules(st, self.at + 6 * 60_000, self.popen)
        self.assertEqual((upd, len(self.spawned)), ({}, 1))
        self.assertEqual(hq.schedule_launches(hq.load_state(), self.at + 6 * 60_000, local=True),
                         [("pulse-check", "2026-10-23T10:07")])  # the watcher's local pass still runs it

    def test_a_watcher_that_polled_recently_keeps_its_job(self):
        self.seed(last_poll_min=3)
        self.assertIsNone(_REAL_WATCHDOG_SLOTS(self.at, popen=self.popen))
        self.assertEqual(self.spawned, [])


class Liveness(TempState):
    """Every poll classifies each running task; idle and lost ones raise `task_stalled` (P1, a 10-min bucketed key)
    until resumed, closed or parked. Shapes: a lost pane with an idle orphan, a lost pane whose transcript ends in a
    result, an idle prompt over a background shell, a normal working task; plus the waits that are never a stall
    (a hold, a decision, a question), an unknown process check and an Orca outage."""

    def setUp(self):
        super().setUp()
        self.addCleanup(hq._clock.__setitem__, "now", None)

    def run_collect(self, data, state, lprobe=None, oprobe=None, now=NOW):
        class Src(Fixture):
            pass
        if lprobe is not None:
            Src.liveness_probe = lambda self_, cands: {k: v for k, v in lprobe.items() if k in cands}
        if oprobe is not None:
            Src.orphan_probe = lambda self_, lost: {k: v for k, v in oprobe.items() if k in lost}
        hq._clock["now"] = now
        with mock.patch.dict(os.environ, {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}):
            snap = hq.collect(Src(copy.deepcopy(data)), state=state, policy={})
        hq.merge_updates(state, snap["_updates"])
        return snap

    def lost_task(self, lost_min=25):
        """A running task whose pane is gone (its handle is in no terminal list) for `lost_min`."""
        data, state, _, _ = with_task("x", created=NOW - 3 * 3_600_000)
        for w in data["worktrees"]:
            for a in w.get("agents") or []:
                a["prompt"] = "something else"
        state["tasks"]["T1"].update(handle="term_gone", repo="acme/app", lost_seen_ms=NOW - lost_min * 60_000)
        return data, state

    def stalled(self, snap):
        return {hq.item_task_id(i): i for i in items(snap, "task_stalled")}

    # ---- the pure classifier
    def test_classifier_classes(self):
        q = hq.TASK_LIVE_QUIET_MIN * 60_000
        turn = NOW - q - 1
        cases = [
            ({"pane": "working", "turn": NOW}, "working"),
            ({"pane": "monitoring", "turn": NOW}, "background"),
            ({"pane": "waiting", "turn": NOW}, "waiting"),
            ({"pane": "done", "turn": turn, "result": True}, "result"),
            ({"pane": "done", "turn": turn, "question": True}, "waiting"),
            ({"pane": "done", "turn": turn, "waits": "H3"}, "waiting"),
            ({"pane": "done", "turn": NOW - q + 60_000}, "working"),  # its turn ended under 10 min ago
            ({"pane": "done", "turn": turn}, "unknown"),  # no process check: never stalled on a guess
            ({"pane": "done", "turn": turn, "probe": {"shell": None}}, "unknown"),
            ({"pane": "done", "turn": turn, "probe": {"shell": True, "sub": False, "age_s": 9999}}, "background"),
            ({"pane": "done", "turn": turn, "probe": {"shell": False, "sub": True, "age_s": 9999}}, "background"),
            ({"pane": "done", "turn": turn, "probe": {"shell": False, "sub": None, "age_s": 9999}}, "background"),
            ({"pane": "done", "turn": turn, "probe": {"shell": False, "sub": False, "age_s": 60}}, "working"),
            ({"pane": "done", "turn": turn, "probe": {"shell": False, "sub": False, "age_s": 9999}}, "idle"),
            ({"pane": "done", "turn": turn, "probe": {"shell": False, "noproc": True, "sub": False, "age_s": 60}}, "idle"),
            ({"lost": True, "orphan": {"alive": True}, "lost_ms": 5}, "lost"),
            ({"lost": True, "orphan": None, "lost_ms": 5}, "lost"),
            ({"lost": True, "orphan": {"alive": True}, "lost_ms": 5, "waits": "D9"}, "waiting"),
            ({"lost": True, "orphan": {"alive": False, "result": ("HQ-RESULT: blocked — x", 7)}, "lost_ms": 5}, "result"),
        ]
        for obs, want in cases:
            with self.subTest(obs=obs):
                self.assertEqual(hq.task_liveness(obs, NOW)["cls"], want)
        self.assertEqual(hq.task_liveness({"lost": True, "orphan": {"alive": True}, "lost_ms": 5}, NOW)["since_ms"], 5)

    def test_waits_on_names_only_holds_on_the_task_or_its_pr_and_decisions_on_its_pane(self):
        t = {"id": "T1", "repo": "acme/app", "handle": "term_a", "worktree_id": "wt1", "pr_ref": "#4242"}
        st = {"holds": {"2": {"id": 2, "status": "open", "refs": ["#4100"], "repo": "acme/app"}}}  # another PR
        self.assertIsNone(hq.task_waits_on(st, t))
        st["holds"]["3"] = {"id": 3, "status": "open", "refs": ["#4242"]}
        self.assertEqual(hq.task_waits_on(st, t), "H3")
        st["holds"]["3"]["status"] = "cleared"
        st["holds"]["4"] = {"id": 4, "status": "open", "refs": ["T1"]}
        self.assertEqual(hq.task_waits_on(st, t), "H4")
        st = {"decisions": {"9": {"id": 9, "status": "open", "handle": "term_a"}}}
        self.assertEqual(hq.task_waits_on(st, t), "D9")
        st["decisions"]["9"]["status"] = "done"
        self.assertIsNone(hq.task_waits_on(st, t))

    # ---- lost panes
    def test_a_lost_idle_orphan_rewakes_every_10_min_with_the_resume_command(self):
        data, state = self.lost_task(lost_min=25)
        snap = self.run_collect(data, state, oprobe={"T1": {"alive": True, "mid": False}})
        (unmet,) = items(snap, "task_unmet")
        self.assertTrue(unmet["key"].endswith("T1@lost"))  # the verdict item keeps its stable key
        st = self.stalled(snap)["T1"]
        self.assertEqual(st["priority"], 1)
        self.assertIn("hq.py resume --task T1 --stop-orphan", st["why"])
        self.assertIn("pane lost since", st["why"])
        self.assertEqual(state["tasks"]["T1"]["liveness"]["cls"], "lost")
        again = self.run_collect(data, state, oprobe={"T1": {"alive": True, "mid": False}}, now=NOW + 60_000)
        self.assertEqual(self.stalled(again)["T1"]["key"], st["key"])  # same bucket: one item, no new wake
        later = self.run_collect(data, state, oprobe={"T1": {"alive": True, "mid": False}}, now=NOW + 11 * 60_000)
        self.assertNotEqual(self.stalled(later)["T1"]["key"], st["key"])  # next bucket: wakes HQ again
        self.assertEqual(hq.item_task_id(self.stalled(later)["T1"]), "T1")
        self.assertNotIn("task_stalled", hq.RESULT_KINDS)
        self.assertNotIn("task_stalled", hq.OBLIGATION_KINDS)

    def test_lost_first_10_min_only_the_lost_item_and_commands_by_process(self):
        data, state = self.lost_task(lost_min=5)
        snap = self.run_collect(data, state, oprobe={"T1": {"alive": True}})
        self.assertEqual(self.stalled(snap), {})
        self.assertEqual(len(items(snap, "task_unmet")), 1)
        for orphan, want in (({"alive": True, "mid": True}, "let its turn end, then `hq.py resume --task T1 --stop-orphan`"),
                             ({"alive": False}, "`hq.py resume --task T1`,"),
                             (None, "`hq.py resume --lost`, then its row's command")):
            with self.subTest(orphan=orphan):
                data, state = self.lost_task(lost_min=25)
                snap = self.run_collect(data, state, oprobe={} if orphan is None else {"T1": orphan})
                self.assertIn(want, self.stalled(snap)["T1"]["why"])

    def test_a_lost_pane_whose_transcript_holds_a_result_is_no_stall(self):
        data, state = self.lost_task(lost_min=600)
        line = "HQ-RESULT: blocked — paused until Monday; next: rerun the migration check"
        snap = self.run_collect(data, state, oprobe={"T1": {"alive": False, "result": (line, NOW - 3_000_000)}})
        self.assertEqual(self.stalled(snap), {})
        self.assertIn("deliver it", items(snap, "task_unmet")[0]["why"])
        self.assertEqual(state["tasks"]["T1"]["liveness"]["cls"], "result")

    # ---- live panes
    def test_an_idle_prompt_with_a_background_shell_is_not_stalled(self):
        data, state, _, _ = with_task("Batch started in the background; I'll read it when it ends.",
                                      created=NOW - 3_600_000, ended=NOW - 30 * 60_000)
        snap = self.run_collect(data, state, lprobe={"T1": {"shell": True, "age_s": 1800, "sub": False}})
        self.assertEqual(self.stalled(snap), {})
        self.assertEqual(state["tasks"]["T1"]["liveness"]["cls"], "background")

    def test_a_normal_working_task(self):
        data, state, wt, _ = with_task("x", created=NOW - 3_600_000)
        agent = next(a for a in wt["agents"] if a.get("prompt", "").startswith("[from OpenHQ] Task T1"))
        agent.update(state="working", mainAgent={"state": "working", "stateStartedAt": NOW - 60_000})
        snap = self.run_collect(data, state, lprobe={})
        self.assertEqual(self.stalled(snap), {})
        self.assertEqual(state["tasks"]["T1"]["liveness"]["cls"], "working")

    def test_an_idle_live_pane_stalls_with_peek_and_send_and_rewakes(self):
        data, state, _, term = with_task("Step 2 is in. Moving on to step 3.", created=NOW - 3_600_000,
                                         ended=NOW - 15 * 60_000)
        probe = {"T1": {"shell": False, "age_s": 900, "sub": False}}
        snap = self.run_collect(data, state, lprobe=probe)
        st = self.stalled(snap)["T1"]
        self.assertIn(f"hq.py peek {term['handle']}", st["why"])
        self.assertIn(f"hq.py send --terminal {term['handle']}", st["why"])
        self.assertIn("hq.py hold set --ref T1", st["why"])
        self.assertEqual(state["tasks"]["T1"]["liveness"]["cls"], "idle")
        later = self.run_collect(data, state, lprobe=probe, now=NOW + 10 * 60_000)
        self.assertNotEqual(self.stalled(later)["T1"]["key"], st["key"])

    def test_a_dead_agent_in_a_listed_pane_stalls(self):
        """ps answered, its transcript exists, no claude process runs its session or worktree: evidence, not unknown."""
        data, state, _, _ = with_task("Step 2 is in.", created=NOW - 3_600_000, ended=NOW - 30 * 60_000)
        snap = self.run_collect(data, state, lprobe={"T1": {"shell": False, "noproc": True, "age_s": 1800, "sub": False}})
        self.assertIn("no claude process runs it", self.stalled(snap)["T1"]["why"])

    def test_the_next_bucket_wakes_hq_even_after_ack_and_wake(self):
        data, state, _, _ = with_task("Step 2 is in.", created=NOW - 3_600_000, ended=NOW - 15 * 60_000)
        probe = {"T1": {"shell": False, "age_s": 900, "sub": False}}
        key = self.stalled(self.run_collect(data, state, lprobe=probe))["T1"]["key"]
        state["acked"], state["woken"] = {key: NOW}, {key: NOW}  # HQ saw bucket k and acked it without acting
        same = self.stalled(self.run_collect(data, state, lprobe=probe, now=NOW + 60_000))["T1"]
        self.assertFalse(same["new"])
        it = self.stalled(self.run_collect(data, state, lprobe=probe, now=NOW + 10 * 60_000))["T1"]
        self.assertTrue(it["new"])
        self.assertNotIn(it["key"], state["woken"])
        self.assertTrue(hq.passes_min_priority(it, 1))
        hq._clock["now"] = NOW + 10 * 60_000
        self.assertEqual(hq.wake_reason([it], state)[0], "p1")

    def test_waiting_on_a_hold_a_decision_or_a_question_is_never_stalled(self):
        probe = {"T1": {"shell": False, "age_s": 900, "sub": False}}
        for name, msg, extra in (
                ("hold on the task", "Step 2 is in.", {"holds": {"1": {"id": 1, "status": "open", "refs": ["T1"]}}}),
                ("decision on its worktree", "Step 2 is in.", "decision"),
                ("question", "Which of the two keys should I use?", {})):
            with self.subTest(name):
                data, state, wt, _ = with_task(msg, created=NOW - 3_600_000, ended=NOW - 30 * 60_000)
                if extra == "decision":
                    extra = {"decisions": {"4": {"id": 4, "status": "open", "worktree_id": wt["worktreeId"]}}}
                state.update(extra)
                snap = self.run_collect(data, state, lprobe=probe)
                self.assertEqual(self.stalled(snap), {})
                self.assertEqual(state["tasks"]["T1"]["liveness"]["cls"], "waiting")
        data, state = self.lost_task(lost_min=25)  # a lost pane parked by a hold on the task: no re-wake either
        state["holds"] = {"1": {"id": 1, "status": "open", "refs": ["T1"]}}
        self.assertEqual(self.stalled(self.run_collect(data, state, oprobe={"T1": {"alive": True}})), {})

    def test_unknown_process_check_and_orca_down_raise_nothing(self):
        data, state, _, _ = with_task("Step 2 is in.", created=NOW - 3_600_000, ended=NOW - 30 * 60_000)
        snap = self.run_collect(data, state)  # the fixture source has no liveness_probe
        self.assertEqual(self.stalled(snap), {})
        self.assertEqual(state["tasks"]["T1"]["liveness"]["cls"], "unknown")
        data, state = self.lost_task(lost_min=25)
        state["tasks"]["T1"]["liveness"] = {"cls": "working", "since_ms": NOW - 1, "why": "its turn runs"}

        class Down(Fixture):
            def terminals(self_):
                raise RuntimeError("orca terminal list: timeout")
        hq._clock["now"] = NOW
        with mock.patch.dict(os.environ, {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}):
            snap = hq.collect(Down(copy.deepcopy(data)), state=state, policy={})
        self.assertEqual(self.stalled(snap), {})
        self.assertEqual(snap["_updates"]["task_liveness"], {})
        self.assertIsNone(snap["_updates"]["liveness_ms"])

    def test_an_idle_task_whose_turn_died_on_an_api_drop_goes_to_auto_resume_first(self):
        data, state, _, _ = with_task("Step 2 is in.", created=NOW - 3_600_000, ended=NOW - 15 * 60_000)
        probe = {"T1": {"shell": False, "age_s": 900, "sub": False}}
        self.assertIn("task_stalled", hq.AUTO_RESUME_KINDS)
        with mock.patch.object(hq, "auto_resume_view", lambda st, tid, now: "owned"):
            self.assertEqual(self.stalled(self.run_collect(data, state, lprobe=probe)), {})
        with mock.patch.object(hq, "auto_resume_view", lambda st, tid, now: "exhausted"), \
                mock.patch.object(hq, "auto_resume_note", lambda st, tid: "auto-resume x3 failed; "):
            self.assertTrue(self.stalled(self.run_collect(data, state, lprobe=probe))["T1"]["why"]
                            .startswith("auto-resume x3 failed; T1"))

    def test_resume_rebind_clears_the_liveness_record(self):
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T1": {"id": "T1", "status": "running", "handle": "term_old",
                                                              "liveness": {"cls": "lost", "since_ms": 1, "why": "x"}}}}))
        with mock.patch.object(hq, "log_action"):
            hq.resume_rebind("T1", "term_new", {"how": "test"})
        self.assertNotIn("liveness", hq.load_state()["tasks"]["T1"])

    # ---- merge, watchdog
    def test_merge_writes_a_record_only_when_it_changes(self):
        st = {"tasks": {"T1": {"id": "T1", "status": "running"}, "T2": {"id": "T2", "status": "done"}}}
        rec = {"cls": "idle", "since_ms": 5, "why": "w"}
        hq.liveness_merge(st, {"task_liveness": {"T1": rec, "T2": rec}, "liveness_ms": 9})
        self.assertEqual((st["tasks"]["T1"]["liveness"], st["liveness_ms"]), (rec, 9))
        self.assertNotIn("liveness", st["tasks"]["T2"])  # a closed task is never re-labelled
        same = st["tasks"]["T1"]["liveness"]
        hq.liveness_merge(st, {"task_liveness": {"T1": dict(rec)}, "liveness_ms": None})
        self.assertIs(st["tasks"]["T1"]["liveness"], same)
        self.assertEqual(st["liveness_ms"], 9)

    def test_watchdog_tick_checks_only_when_no_poll_did_and_writes_only_liveness(self):
        hq.STATE_FILE.write_text(json.dumps({"liveness_ms": NOW - 60_000, "acked": {}, "tasks": {
            "T1": {"id": "T1", "status": "running", "created_ms": NOW - 3_600_000}}}))
        calls = []

        def collector(src, **kw):
            calls.append(kw)
            return {"errors": [], "attention": [{"kind": "task_stalled", "key": "task_stalled:w:T1@idle-1-2"}],
                    "_updates": {"liveness_ms": NOW, "task_lost_seen": {"T1": NOW - 5},
                                 "task_liveness": {"T1": {"cls": "idle", "since_ms": 1, "why": "w"}},
                                 "task_verdicts": {"T1": None}, "baseline_ms": 1}}
        self.assertIsNone(hq.liveness_tick(hq.load_state(), None, NOW, collector))  # a poll ran a minute ago
        self.assertEqual(calls, [])
        out = hq.liveness_tick(hq.load_state(), None, NOW + hq.TASK_LIVE_QUIET_MIN * 60_000, collector)
        self.assertEqual(out, {"checked": True, "tasks": {"T1": "idle"}, "stalled": ["task_stalled:w:T1@idle-1-2"]})
        self.assertEqual((calls[0]["with_pr"], calls[0]["with_inbox"], calls[0]["check_models"]), (False, False, False))
        t = hq.load_state()["tasks"]["T1"]
        self.assertEqual((t["liveness"]["cls"], t["lost_seen_ms"]), ("idle", NOW - 5))
        self.assertNotIn("verdict", t)  # nothing else of the partial snapshot is written
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T1": {"id": "T1", "status": "done"}}}))
        self.assertIsNone(hq.liveness_tick(hq.load_state(), None, NOW * 2, collector))  # nothing running

    def test_the_watchdog_tick_runs_the_liveness_check_before_its_judgement(self):
        hq._clock["now"] = NOW
        hq.STATE_FILE.write_text(json.dumps({"watch": {"watchdog": {"first_ms": NOW - 60_000}},
                                             "hq_context": {"ms": NOW - 60_000, "handle": "term_hq"}}))
        seen, out = [], io.StringIO()
        with mock.patch.object(hq, "liveness_tick", lambda st, src, now: seen.append(now) or {"checked": True}), \
                mock.patch.object(hq, "locate", lambda h: (None, None, None)), \
                mock.patch.object(hq, "stray_watchers", lambda keep: []), mock.patch.object(hq, "log_action"), \
                mock.patch("sys.stdout", out):
            try:
                hq.cmd_watchdog(SimpleNamespace(dry_run=False),
                                src=SimpleNamespace(terminals=lambda: [], worktrees=lambda: []),
                                alive=lambda pid: False, kill=lambda pid, sig: None, send=lambda a: (1, {}))
            except SystemExit:
                pass
        self.assertEqual(seen, [NOW])
        self.assertEqual(json.loads(out.getvalue())["liveness"], {"checked": True})

    def test_the_kind_is_registered(self):
        self.assertEqual(hq.PRIORITY["task_stalled"], 1)
        self.assertEqual(hq.LABEL["task_stalled"], "TASK STALLED")


class ResultWake(TempState):
    """A PR task printed «HQ-RESULT: done» with a monitoring pane while a stack check sat IN_PROGRESS, so its verdict
    stayed «CI running» (task_progress, a digest): no result wake, no pending name. Now a progress item that carries
    the turn's HQ-RESULT wakes HQ as a result and needs a name; a stack check is not CI; a user-asked task's dead turn
    or silent terminal reaches HQ within 10 minutes."""

    MONITORING = {"state": "working", "workingMode": "monitoring"}  # the live row of a pane with a background monitor
    GRAPHITE = {"name": "Graphite / mergeability_check", "status": "IN_PROGRESS", "conclusion": "",
                "startedAt": "2026-10-22T10:00:00Z"}

    def setUp(self):
        super().setUp()
        self.addCleanup(hq._clock.__setitem__, "now", None)

    def pr_task(self, checks, msg="CI watched.\nHQ-RESULT: done — retry limit in #7, required checks green",
                ended=NOW - 60_000, pane=None, **task):
        data, state, wt, term = with_task(msg, shape="ship", deliver="pr", ended=ended, created=ended - 3_600_000,
                                          user_asked=True, repo="acme/app", **task)
        state["result_gate_since_ms"] = 1  # fixture time predates the first poll (0 reads as unset)
        agent = next(a for w in data["worktrees"] for a in w.get("agents") or []
                     if a.get("lastAssistantMessage") == msg)
        agent.update(pane or self.MONITORING)
        data["pr"][wt["path"]] = {**_ref_pr(head="c" * 40, checks=checks), "number": 7}
        data["heads"] = {wt["path"]: "c" * 40}
        return data, state, wt, term

    def task_items(self, snap):
        return [i for i in items(snap) if i["kind"].startswith("task_")]

    def quiet_rest(self, data, state):
        """Ack every other item of the live fixture, so a wake can only come from the task under test."""
        snap = snapshot(copy.deepcopy(data), state=copy.deepcopy(state))
        state["acked"] = {i["key"]: 1 for i in items(snap) if hq.item_task_id(i) != "T1"}
        state["baseline_ms"] = 0

    def watch(self, data, state):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps(state))
        hq._clock["now"] = NOW
        env = {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}
        with mock.patch.dict(os.environ, env), mock.patch.object(hq, "load_policy", return_value=FULL_POLICY), \
                mock.patch.object(hq, "log_action"):
            kind, snap = hq.watch_loop(0, 0, 2, notify_user=False, src=Fixture(data), sleep=lambda s: None)
        return kind, snap, hq.load_state()

    # ---- a registered result always wakes, whatever its verdict and pane
    def test_a_done_turn_with_ci_still_running_and_a_monitoring_pane_wakes_hq_as_a_result(self):
        data, state, _, _ = self.pr_task(RUNNING)
        self.quiet_rest(data, state)
        kind, snap, st = self.watch(data, state)
        self.assertEqual(kind, "fresh")  # the watcher woke HQ on this poll
        (it,) = [i for i in self.task_items(snap) if hq.item_task_id(i) == "T1"]
        self.assertEqual((it["kind"], it.get("result_line")), ("task_progress", True))
        self.assertEqual(st["watch"]["last_reason"], "result")
        self.assertIn(it["key"], st["woken"])
        t = st["tasks"]["T1"]
        self.assertEqual(t["result_ms"], NOW - 60_000)
        self.assertEqual(hq.result_need(t, 0), "name")  # the ack and the Stop gate see it
        self.assertEqual([x["id"] for x, _ in hq.results_undelivered(st)], ["T1"])
        self.assertEqual(t["liveness"]["cls"], "background")  # monitoring pane: never stalled, the result wakes
        kind2, _, _ = self.watch(data, st)  # the same poll again: the key is in `woken`, no second wake
        self.assertEqual(kind2, "timeout")

    def test_a_stack_check_is_not_ci(self):
        data, state, _, _ = self.pr_task(GREEN + [self.GRAPHITE])
        (it,) = self.task_items(snapshot(data, state=state))
        self.assertEqual(it["kind"], "task_done")
        self.assertIn("CI green", it["why"])
        self.assertEqual(hq.summarize_pr({"statusCheckRollup": RUNNING + [self.GRAPHITE]})["checks_pending"], 1)

    def test_an_already_named_result_does_not_wake_again(self):
        data, state, _, _ = self.pr_task(RUNNING, named_ms=NOW - 30_000, result="HQ-RESULT: done — x",
                                         result_ms=NOW - 60_000)
        self.quiet_rest(data, state)
        (it,) = self.task_items(snapshot(copy.deepcopy(data), state=copy.deepcopy(state)))
        self.assertEqual(it["kind"], "task_progress")
        self.assertNotIn("result_line", it)
        kind, _, st = self.watch(data, state)
        self.assertEqual(kind, "timeout")
        self.assertIsNone(hq.result_need(st["tasks"]["T1"], 0))

    def test_a_background_watch_turn_without_hq_result_stays_a_digest(self):
        data, state, _, _ = self.pr_task(RUNNING, msg="Pushed; the monitor runs, I'll be back when CI ends.")
        (it,) = self.task_items(snapshot(data, state=state))
        self.assertEqual(it["kind"], "task_progress")
        self.assertNotIn("result_line", it)
        self.assertTrue(hq.is_digest(it))
        self.assertIsNone(hq.result_need(state["tasks"]["T1"], 0))

    def test_a_name_given_while_ci_ran_does_not_cover_the_ci_verdict(self):
        data, state, _, _ = self.pr_task(RUNNING)
        snapshot(data, state=state)
        self.assertEqual(hq.result_need(state["tasks"]["T1"], 0), "name")
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps(state))
        with mock.patch.object(hq, "is_hq_home", return_value=True), \
                mock.patch.object(hq, "task_session", return_value=False), mock.patch.object(hq, "log_action"):
            self.assertIsNone(hq.result_gate({"last_assistant_message": "T1 pushed, CI still runs", "cwd": "/x"}))
        st = hq.load_state()
        self.assertIsNone(hq.result_need(st["tasks"]["T1"], 0))  # delivered for now
        self.assertEqual(st["tasks"]["T1"]["named_progress_ms"], NOW - 60_000)
        data["pr"][next(iter(data["pr"]))]["statusCheckRollup"] = GREEN  # CI turns green
        st.pop("pr_cache", None)
        snap = snapshot(data, state=st)
        self.assertEqual([i["kind"] for i in self.task_items(snap)], ["task_done"])
        self.assertEqual(hq.result_need(st["tasks"]["T1"], 0), "name+close")  # the green verdict is news again

    # ---- user-asked tasks reach HQ within 10 min of a dead turn
    def test_quiet_threshold_leaves_room_for_the_poll(self):
        self.assertEqual(hq.task_quiet_min({}), hq.TASK_LIVE_QUIET_MIN)
        self.assertEqual(hq.task_quiet_min({"user_asked": True}, 120), 7)  # 7 + 2 (interval) + 1 (poll run) = 10
        self.assertEqual(hq.task_quiet_min({"user_asked": True}, 60), 8)
        self.assertEqual(hq.task_quiet_min({"user_asked": True}), 7)  # the default interval
        self.assertEqual(hq.task_quiet_min({"user_asked": True}, 600), 3)  # never below 3
        quiet = hq.task_quiet_min({"user_asked": True}, 120)
        turn = NOW - quiet * 60_000 - 1
        probe = {"shell": False, "sub": False, "age_s": 9999}
        self.assertEqual(hq.task_liveness({"pane": "done", "turn": turn, "probe": probe, "quiet_min": quiet},
                                          NOW)["cls"], "idle")
        self.assertEqual(hq.task_liveness({"pane": "done", "turn": turn, "probe": probe}, NOW)["cls"], "working")

    def _collect(self, data, state, lprobe, now=NOW):
        class Src(Fixture):
            pass
        Src.liveness_probe = lambda self_, cands: {k: v for k, v in lprobe.items() if k in cands}
        hq._clock["now"] = now
        with mock.patch.dict(os.environ, {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}):
            snap = hq.collect(Src(copy.deepcopy(data)), state=state, policy={})
        hq.merge_updates(state, snap["_updates"])
        return snap

    def test_a_dead_turn_of_a_user_asked_task_stalls_by_minute_7_and_wakes_past_a_widened_window(self):
        probe = {"T1": {"shell": False, "age_s": 9999, "sub": False}}
        got = {}
        for user_asked in (True, False):
            data, state, _, _ = with_task("API Error: Connection error.", created=NOW - 3_600_000,
                                          ended=NOW - int(7.5 * 60_000), user_asked=user_asked)
            got[user_asked] = items(self._collect(data, state, probe), "task_stalled")
        self.assertEqual([hq.item_task_id(i) for i in got[True]], ["T1"])
        self.assertEqual(got[False], [])
        (it,) = got[True]
        self.assertEqual(it["priority"], 1)
        state = {"watch": {"wakes": [NOW - i * 60_000 for i in range(10)], "last_wake_ms": NOW - 60_000}}
        hq._clock["now"] = NOW
        reason, window = hq.wake_reason([{**it, "new": True}], state)
        self.assertGreater(window, hq.BATCH_MINUTES)  # the batch window is widened
        self.assertEqual(reason, "p1")

    def test_a_silent_working_user_asked_claude_task_is_p1_stuck_by_minute_7_others_keep_30(self):
        for user_asked, want in ((True, [1]), (False, [])):
            data, state, wt, term = with_task("x", created=NOW - 3_600_000, ended=NOW - 20 * 60_000,
                                              user_asked=user_asked)
            agent = next(a for w in data["worktrees"] for a in w.get("agents") or [] if a.get("lastAssistantMessage") == "x")
            agent.update(state="working", mainAgent={"state": "working", "stateStartedAt": NOW - 20 * 60_000})
            next(t for t in data["terminals"] if t["handle"] == term["handle"])["lastOutputAt"] = NOW - 8 * 60_000
            got = [i for i in items(snapshot(data, state=state), "stuck") if i["handle"] == term["handle"]]
            self.assertEqual([i["priority"] for i in got], want, user_asked)
            if user_asked:  # another agent's TUI may sit quiet while it works: it keeps the 30-min mark
                state["tasks"]["T1"]["agent"] = "codex"
                self.assertFalse([i for i in items(snapshot(data, state=state), "stuck")
                                  if i["handle"] == term["handle"]])


class LivenessBgSilent(TempState):
    """An ended turn whose only activity is a background shell that printed nothing for 45 min (policy [liveness]
    bg_silent_min) is `bg_silent`: a P1 `task_stalled` with peek/nudge. A shell still printing, a reported result, a
    question, a known wait (hold, decision) and an output file not found raise none."""
    SILENT = {"shell": True, "sub": False, "age_s": 3 * 3600, "bg_out_age_s": 3 * 3600}

    def setUp(self):
        super().setUp()
        self.addCleanup(hq._clock.__setitem__, "now", None)

    def run_collect(self, data, state, lprobe, now=NOW, policy=None):
        class Src(Fixture):
            pass
        Src.liveness_probe = lambda self_, cands: {k: v for k, v in lprobe.items() if k in cands}
        hq._clock["now"] = now
        with mock.patch.dict(os.environ, {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}):
            snap = hq.collect(Src(copy.deepcopy(data)), state=state, policy=policy or {})
        hq.merge_updates(state, snap["_updates"])
        return snap

    def stalled(self, snap):
        return {hq.item_task_id(i): i for i in items(snap, "task_stalled")}

    def task(self, msg="Test run started in the background; I'll read it when it ends.", ended_min=50, monitoring=False):
        data, state, wt, term = with_task(msg, created=NOW - 4 * 3_600_000, ended=NOW - ended_min * 60_000)
        if monitoring:
            agent = next(a for a in wt["agents"] if a.get("prompt", "").startswith("[from OpenHQ] Task T1"))
            agent["workingMode"] = "monitoring"
        return data, state, term

    def test_classifier(self):
        m = hq.TASK_BG_SILENT_MIN
        self.assertEqual(m, 45)
        turn = NOW - (m + 5) * 60_000
        s = dict(self.SILENT)
        cases = [
            ({"pane": "done", "turn": turn, "probe": s}, "bg_silent"),
            ({"pane": "done", "turn": turn, "probe": {**s, "bg_out_age_s": 60}}, "background"),  # still printing
            ({"pane": "done", "turn": turn, "probe": {**s, "bg_out_age_s": None}}, "background"),  # no output file
            ({"pane": "done", "turn": turn, "probe": {k: v for k, v in s.items() if k != "bg_out_age_s"}}, "background"),
            ({"pane": "done", "turn": NOW - (m - 5) * 60_000, "probe": s}, "background"),  # turn ended 40 min ago
            ({"pane": "done", "turn": turn, "probe": {**s, "age_s": 60}}, "background"),  # transcript changed
            ({"pane": "done", "turn": turn, "probe": {**s, "sub": True}}, "background"),  # a subagent runs
            ({"pane": "done", "turn": turn, "probe": {**s, "sub": None}}, "background"),
            ({"pane": "done", "turn": turn, "probe": s, "result": True}, "result"),  # it reported (a gate or CI wait)
            ({"pane": "done", "turn": turn, "probe": s, "question": True}, "waiting"),
            ({"pane": "done", "turn": turn, "probe": s, "waits": "H3"}, "waiting"),  # a known wait
            ({"pane": "done", "turn": turn, "probe": s, "bg_min": 120}, "background"),  # policy override
            ({"pane": "done", "turn": turn, "probe": {**s, "shell": False}}, "idle"),  # the plain idle stays
            ({"pane": "monitoring", "turn": turn, "probe": s}, "bg_silent"),  # Orca's monitoring pane: same rule
            ({"pane": "monitoring", "turn": turn}, "background"),  # not probed
            ({"pane": "monitoring", "turn": turn, "probe": {**s, "bg_out_age_s": 60}}, "background"),
            ({"pane": "monitoring", "turn": turn, "probe": s, "result": True}, "background"),
            ({"pane": "monitoring", "turn": turn, "probe": s, "waits": "D4"}, "background"),
            ({"pane": "monitoring", "turn": turn, "probe": s, "question": True}, "background"),
        ]
        for obs, want in cases:
            with self.subTest(obs=obs):
                self.assertEqual(hq.task_liveness(obs, NOW)["cls"], want)
        rec = hq.task_liveness({"pane": "done", "turn": turn, "probe": s}, NOW)
        self.assertEqual(rec["since_ms"], turn)
        self.assertIn("background shell printed nothing for 45+ min", rec["why"])
        self.assertIn("bg_silent", hq.LIVE_STALLED)

    def test_policy_key(self):
        for pol, want in (({}, 45), ({"liveness": {"bg_silent_min": 90}}, 90), ({"liveness": {"bg_silent_min": 5}}, 45),
                          ({"liveness": {"bg_silent_min": "90"}}, 45), ({"liveness": {"bg_silent_min": True}}, 45),
                          (None, 45)):
            with self.subTest(pol=pol):
                self.assertEqual(hq.task_bg_silent_min(pol), want)

    def test_a_silent_shell_stalls_with_peek_and_a_careful_nudge_and_rewakes(self):
        data, state, term = self.task(ended_min=50)
        snap = self.run_collect(data, state, {"T1": dict(self.SILENT)})
        st = self.stalled(snap)["T1"]
        self.assertEqual(st["priority"], 1)
        self.assertIn(f"hq.py peek {term['handle']}", st["why"])
        self.assertIn(f"hq.py send --terminal {term['handle']}", st["why"])
        self.assertIn("stop only a hung command", st["why"])
        self.assertIn("A wait loop on CI or a gate", st["why"])  # a silent until-loop is parked, not killed
        self.assertIn("@bg_silent-", st["key"])
        self.assertEqual(state["tasks"]["T1"]["liveness"]["cls"], "bg_silent")
        later = self.stalled(self.run_collect(data, state, {"T1": dict(self.SILENT)}, now=NOW + 10 * 60_000))["T1"]
        self.assertNotEqual(later["key"], st["key"])  # it wakes HQ again every 10 min like idle

    def test_a_shell_still_printing_is_no_stall(self):
        data, state, _ = self.task(ended_min=180)
        snap = self.run_collect(data, state, {"T1": {**self.SILENT, "bg_out_age_s": 120}})
        self.assertEqual(self.stalled(snap), {})
        self.assertEqual(state["tasks"]["T1"]["liveness"]["cls"], "background")

    def test_output_file_not_found_or_under_45_min_is_no_stall(self):
        for name, ended, probe in (("no output file", 180, {**self.SILENT, "bg_out_age_s": None}),
                                   ("turn ended 30 min ago", 30, dict(self.SILENT))):
            with self.subTest(name):
                data, state, _ = self.task(ended_min=ended)
                self.assertEqual(self.stalled(self.run_collect(data, state, {"T1": probe})), {})
                self.assertEqual(state["tasks"]["T1"]["liveness"]["cls"], "background")

    def test_a_reported_gate_or_a_known_wait_is_no_stall(self):
        for name, msg, extra in (
                ("HQ-RESULT names the CI wait", "CI runs. HQ-RESULT: blocked — waiting for CI run 123 on #7", {}),
                ("hold on the task", "The test suite runs in the background.",
                 {"holds": {"1": {"id": 1, "status": "open", "refs": ["T1"]}}}),
                ("question", "Should I rerun the whole test suite?", {})):
            for monitoring in (False, True):
                with self.subTest(name, monitoring=monitoring):
                    data, state, _ = self.task(msg, ended_min=180, monitoring=monitoring)
                    state.update(copy.deepcopy(extra))
                    self.assertEqual(self.stalled(self.run_collect(data, state, {"T1": dict(self.SILENT)})), {})
                    self.assertNotEqual(state["tasks"]["T1"]["liveness"]["cls"], "bg_silent")

    def test_an_orca_monitoring_pane_with_a_silent_shell_stalls_only_past_45_min(self):
        data, state, _ = self.task(ended_min=50, monitoring=True)
        self.assertIn("T1", self.stalled(self.run_collect(data, state, {"T1": dict(self.SILENT)})))
        data, state, _ = self.task(ended_min=30, monitoring=True)
        self.assertEqual(self.stalled(self.run_collect(data, state, {"T1": dict(self.SILENT)})), {})
        self.assertEqual(state["tasks"]["T1"]["liveness"]["cls"], "background")

    def test_policy_override_raises_the_threshold(self):
        data, state, _ = self.task(ended_min=50)
        snap = self.run_collect(data, state, {"T1": dict(self.SILENT)}, policy={"liveness": {"bg_silent_min": 120}})
        self.assertEqual(self.stalled(snap), {})
        self.assertEqual(state["tasks"]["T1"]["liveness"]["cls"], "background")

    def test_bg_output_age_reads_the_newest_task_output_of_the_session(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        sess = "0f0f0f0f-1111-4222-8333-444455556666"
        tasks = root / f"claude-{os.getuid()}" / "-home-dev-work-app" / sess / "tasks"
        tasks.mkdir(parents=True)
        now = time.time()
        for name, age in (("old.output", 7 * 3600), ("newer.output", 2 * 3600)):
            (tasks / name).write_text("x")
            os.utime(tasks / name, (now - age, now - age))
        (tasks.parent.parent / "other-session" / "tasks").mkdir(parents=True)
        (tasks.parent.parent / "other-session" / "tasks" / "fresh.output").write_text("x")  # another session's
        self.assertAlmostEqual(hq.bg_output_age_s(sess, (root,)), 2 * 3600, delta=60)
        self.assertIsNone(hq.bg_output_age_s("no-such-session", (root,)))
        self.assertIsNone(hq.bg_output_age_s(sess, (root / "missing",)))


class GithubDisabledApis(TempState):
    """The github sweep learns repo APIs that are off from its own stream-json tool results and stops asking."""

    @staticmethod
    def stream(*pairs, reply="SEEN 0\nNOTHING FOR THE OWNER"):
        ev = []
        for i, (cmd, result) in enumerate(pairs):
            ev.append({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": cmd}}]}})
            ev.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"t{i}", "content": [{"type": "text", "text": result}]}]}})
        ev.append({"type": "result", "result": reply})
        return "\n".join(json.dumps(e) for e in ev)

    def test_only_an_explicit_disabled_answer_on_one_repo_api_is_learned(self):
        out = self.stream(
            ("gh api 'repos/acme/app/code-scanning/alerts?state=open'", "gh: Code scanning is not enabled (HTTP 403)"),
            ("gh api 'repos/acme/web/dependabot/alerts?state=open'", "gh: Dependabot alerts are disabled (HTTP 403)"),
            ("gh api 'repos/acme/lib/secret-scanning/alerts'", "gh: API rate limit exceeded (HTTP 403)"),
            ("gh api repos/acme/a/dependabot/alerts; gh api repos/acme/b/dependabot/alerts", "not enabled"))
        self.assertEqual(hq.github_disabled_from_stream(out), {"acme/app code-scanning", "acme/web dependabot"})

    def test_learned_pairs_fill_the_prompt_and_expire(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        out = self.stream(("gh api repos/acme/app/code-scanning/alerts", "no analysis found"))
        self.assertEqual(hq.github_disabled_learn(out, now=NOW), ["acme/app code-scanning"])
        state = hq.load_state()
        self.assertEqual(hq.github_disabled_text(state, now=NOW), "acme/app code-scanning")
        self.assertEqual(hq.github_disabled_text(state, now=NOW + 15 * 86_400_000), "none")
        prompt, _ = hq.schedule_prompt("github-sweep", state)
        self.assertNotIn("<disabled GitHub APIs>", prompt)
        hq.github_disabled_learn(self.stream(), now=NOW + 15 * 86_400_000)  # expired entries are dropped
        self.assertEqual(hq.load_state()["github_disabled"], {})

    def test_the_run_reads_the_reply_from_the_stream_and_learns_from_it(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        out = self.stream(("gh api repos/acme/app/dependabot/alerts", "Dependabot alerts are disabled"))

        def runner(prompt, tools, model=None):
            return 0, out, ""
        with mock.patch.object(hq, "DRY_RUN", False), mock.patch.object(hq, "SWEEP_CWD", self.tmp / "sweep"), \
                mock.patch("builtins.print"):
            rc = hq.cmd_schedule_run(SimpleNamespace(name="github-sweep", slot="test-manual"), runner=runner)
        self.assertEqual(rc, 0)
        self.assertIn("acme/app dependabot", hq.load_state()["github_disabled"])

    def test_stream_result_falls_back_to_plain_text_and_fails_a_stream_without_result(self):
        self.assertEqual(hq.stream_result("SEEN 0\nNOTHING FOR THE OWNER"), "SEEN 0\nNOTHING FOR THE OWNER")
        self.assertEqual(hq.stream_result(json.dumps({"type": "system", "subtype": "init"})), "")
        with mock.patch.object(hq.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")) as r, \
                mock.patch.object(hq, "SWEEP_DENY", self.tmp / "deny.json"), \
                mock.patch.object(hq, "SWEEP_CWD", self.tmp / "sweep"):
            (self.tmp / "deny.json").write_text("{}")
            hq.run_claude("p", "Bash", stream=True)
            self.assertIn("stream-json", r.call_args[0][0])


class InboxTruth(TempState):
    """The GitHub PR inbox is asked in pieces (an id-only search, the PR fields by node id in batches of INBOX_BATCH
    in parallel, requested + merged + viewer in one light call). A failed batch uses the cached copy of those PRs and
    still counts as a failed poll (the cache time does not move); a PR without a cached copy fails the poll. A cut
    body or a 504 is a transient provider error, never a crash or an auth problem. The snapshot never says "nothing"
    for a source whose last poll failed."""

    IDS = [f"PR_kw{i:03d}" for i in range(7)]

    def setUp(self):
        super().setUp()
        p = mock.patch.object(hq, "qa_team", return_value=("acme", "qa"))
        p.start()
        self.addCleanup(p.stop)

    def pr(self, i, **kw):
        return {"id": i, "number": int(i[-3:]) + 100, "title": f"t{i}", "body": "long body",
                "repository": {"nameWithOwner": "acme/app"},
                "comments": {"nodes": [{"id": "c", "bodyText": "x" * 500}]}, **kw}

    def fake_run(self, fail_batch=None, rest_fail=None, ids_out=None):
        calls = []

        def run(cmd, timeout=30, **_):
            q = next((a[len("query="):] for a in cmd if a.startswith("query=")), "")
            calls.append(q)
            if "teams" in " ".join(cmd):
                return 0, "qa1\nqa2\n", ""
            if q == hq.INBOX_IDS_QUERY:
                return ids_out if ids_out else (0, json.dumps({"data": {"authored": {"nodes": [
                    {"id": i} for i in self.IDS] + [{}]}}}), "")
            if q == hq.INBOX_REST_QUERY:
                if rest_fail:
                    return 1, "", rest_fail
                return 0, json.dumps({"data": {"requested": {"nodes": [{"number": 7}]}, "merged": {"nodes": []},
                                               "viewer": {"login": "me"}}}), ""
            if q.startswith("query { nodes(ids:"):
                ids = json.loads(q[q.index("["):q.index("]") + 1])
                if fail_batch and ids[0] in fail_batch:
                    return 1, "", "unexpected end of JSON input"
                return 0, json.dumps({"data": {"nodes": [self.pr(i) for i in ids]}}), ""
            raise AssertionError(f"unexpected call {cmd[:4]}")
        return run, calls

    def test_the_inbox_is_asked_in_pieces_and_keeps_its_shape(self):
        run, calls = self.fake_run()
        seen = []
        with mock.patch.object(hq, "run", side_effect=run), \
                mock.patch.object(hq.LiveSource, "_complete_checks", lambda self, n: seen.append(n["id"])):
            res = hq.LiveSource().inbox()
        self.assertEqual(sorted(seen), self.IDS)  # every fresh PR's check list is completed
        self.assertNotIn("error", res)
        self.assertEqual([n["id"] for n in res["authored"]["nodes"]], self.IDS)  # search order, the {} entry skipped
        self.assertEqual(sum(q.startswith("query { nodes(ids:") for q in calls), 2)  # 5 + 2
        n = res["authored"]["nodes"][0]
        self.assertEqual(("body" in n, len(n["comments"]["nodes"][0]["bodyText"])), (False, 300))
        self.assertEqual((res["requested"]["nodes"], res["viewer"], res["qa_members"]),
                         ([{"number": 7}], {"login": "me"}, ["qa1", "qa2"]))
        self.assertNotIn("partial", res)
        for q in (hq.INBOX_QUERY, hq.INBOX_REST_QUERY, hq.INBOX_IDS_QUERY, hq.inbox_nodes_query(self.IDS[:2])):
            self.assertEqual(q.count("{"), q.count("}"), q[:60])  # one brace too many would break every call
        self.assertIn(hq.INBOX_PR_FIELDS, hq.INBOX_QUERY)  # one field block for both forms

    def test_no_qa_team_asks_no_team_members(self):
        run, calls = self.fake_run()
        with mock.patch.object(hq, "qa_team", return_value=(None, None)), \
                mock.patch.object(hq, "run", side_effect=run), \
                mock.patch.object(hq.LiveSource, "_complete_checks", lambda self, n: None):
            res = hq.LiveSource().inbox()
        self.assertIsNone(res["qa_members"])
        self.assertNotIn("qa_error", res)

    def test_a_failed_batch_uses_the_cached_copies_and_says_partial(self):
        cached = {"id": "PR_kw005", "number": 105, "title": "cached"}
        with hq.locked_state() as st:
            st["inbox_cache"] = {"ts": 1, "data": {"authored": {"nodes": [cached, {**cached, "id": "PR_kw006"}]},
                                                    "requested": {"nodes": []}, "merged": {"nodes": []},
                                                    "viewer": {"login": "me"}}}
        run, _ = self.fake_run(fail_batch={"PR_kw005"})
        seen = []
        with mock.patch.object(hq, "run", side_effect=run), \
                mock.patch.object(hq.LiveSource, "_complete_checks", lambda self, n: seen.append(n["id"])):
            res = hq.LiveSource().inbox()
        self.assertEqual(sorted(seen), self.IDS[:5])  # a cached copy is never re-completed
        self.assertEqual(len(res["authored"]["nodes"]), 7)
        self.assertEqual(res["authored"]["nodes"][5]["title"], "cached")
        self.assertIn("unexpected end of JSON input", res["partial"][0])
        run, _ = self.fake_run(rest_fail="gh: HTTP 504")
        with mock.patch.object(hq, "run", side_effect=run):
            res = hq.LiveSource().inbox()
        self.assertEqual(res["viewer"], {"login": "me"})
        self.assertIn("review requests and merges from the cached inbox: gh: HTTP 504", res["partial"])

    def test_a_failed_batch_without_a_cached_copy_fails_the_poll(self):
        run, _ = self.fake_run(fail_batch={"PR_kw000"})
        with mock.patch.object(hq, "run", side_effect=run):
            res = hq.LiveSource().inbox()
        self.assertEqual(set(res), {"error"})
        self.assertIn("5 without a cached copy", res["error"])

    def test_a_cut_body_or_a_504_is_a_transient_provider_error(self):
        for out in ((1, "", "unexpected end of JSON input\n"), (1, "", "gh: HTTP 504"),
                    (0, '{"data": {"authored": {"nod', ""), (0, '{"errors": [{"message": "x"}]}', "")):
            run, _ = self.fake_run(ids_out=out)
            with mock.patch.object(hq, "run", side_effect=run):
                res = hq.LiveSource().inbox()
            self.assertEqual(set(res), {"error"}, out)
            self.assertFalse(hq.source_auth("gh_inbox", res["error"]), out)

    def test_a_search_result_without_a_usable_id_fails_the_poll(self):
        bad = (0, json.dumps({"data": {"authored": {"nodes": [{"id": "PR_kw000"}, {"id": "bad id!"}]}}}), "")
        run, _ = self.fake_run(ids_out=bad)
        with mock.patch.object(hq, "run", side_effect=run):
            res = hq.LiveSource().inbox()
        self.assertEqual(res, {"error": "PR inbox: 1 of 2 search results without a usable node id"})

    def test_a_partial_poll_counts_as_failed_keeps_the_cache_time_and_the_snapshot_says_so(self):
        good = {"viewer": {"login": "me"}, "qa_members": [], "authored": {"nodes": []}, "requested": {"nodes": []},
                "merged": {"nodes": []}}
        data = copy.deepcopy(FIXTURE)
        data["inbox"] = {**good, "partial": ["2 PR(s) from the cached inbox: gh: HTTP 504"]}
        state = {"inbox_cache": {"ts": 5, "data": good}}
        snap = snapshot(data, state=state)
        self.assertEqual(state["inbox_cache"]["ts"], 5)  # the next poll asks again
        self.assertEqual(state["sources"]["gh_inbox"]["fails"], 1)
        self.assertTrue(any("PR inbox: partial: 2 PR(s) from the cached inbox" in e for e in snap["errors"]))
        line = next(l for l in hq.brief(snap).splitlines() if l.startswith("! not verified"))
        self.assertIn("gh_inbox (1 failed poll(s)", line)
        self.assertIn(line[:60], hq.cycle(snap))
        data["inbox"] = good
        snap = snapshot(data, state=state)
        self.assertNotIn("not verified", hq.brief(snap))
        self.assertIsNone(hq.sources_blind_line({"gh_inbox": {"fails": 0}}))

    def test_the_watcher_s_nothing_new_lines_name_a_blind_source(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        self.assertEqual(hq.blind_suffix(), "")
        with hq.locked_state() as st:
            st["sources"] = {"gh_inbox": {"fails": 2, "since_ms": NOW, "last_error": "gh: HTTP 504"},
                             "orca": {"fails": 0}}
        suf = hq.blind_suffix()
        self.assertTrue(suf.startswith(" ! not verified: gh_inbox (2 failed poll(s)"), suf)
        self.assertNotIn("orca", suf)
        for fn in (hq.cmd_watch, hq.park):  # both "nothing new" outputs carry it
            self.assertIn("blind_suffix()", inspect.getsource(fn))


class ReviewVerdicts(TempState):
    """A colleague's approval reaches HQ as a `pr_comment` (decided once, at the poll that sees it); approvals and
    change requests read each reviewer's latest verdict (latestOpinionatedReviews), never a later COMMENTED, and a
    re-requested reviewer keeps no verdict; a `pr_bot_review` item says how many review threads are unresolved."""

    @staticmethod
    def review(rid, login, state="APPROVED", text="", at="2026-10-21T10:00:00Z"):
        return {"id": rid, "state": state, "submittedAt": at, "url": f"https://x/{rid}", "bodyText": text,
                "author": {"login": login}}

    def node(self, reviews=(), **kw):
        return _pr(7, **{"comments": {"nodes": []}, "reviews": {"nodes": list(reviews)}, "reviewThreads": {"nodes": []},
                         **kw})

    def inbox(self, *nodes):
        return {"viewer": {"login": "me"}, "qa_members": [], "authored": {"nodes": list(nodes)},
                "requested": {"nodes": []}, "merged": {"nodes": []}}

    def test_an_approval_is_a_pr_comment_but_the_backlog_of_an_old_state_is_seeded_silently(self):
        old = hq.pr_comment_poll(self.inbox(self.node()), {}, 1000, "2026-10-21")
        self.assertEqual(old["v"], 2)
        nxt = hq.pr_comment_poll(self.inbox(self.node([self.review("r1", "alice")])), old, 2000, "2026-10-21")
        (it,) = nxt["pending"]
        self.assertTrue(it["why"].startswith("PR #7 approved by alice"), it["why"])
        self.assertTrue(it["evidence"]["approval_only"])
        self.assertEqual(it["evidence"]["comments"][0]["state"], "APPROVED")
        pre = {k: v for k, v in old.items() if k != "v"}  # a state from before approvals were fetched
        seeded = hq.pr_comment_poll(self.inbox(self.node([self.review("r1", "alice")])), pre, 2000, "2026-10-21")
        self.assertEqual(seeded["pending"], [])
        self.assertIn("r1", seeded["seen"])
        said = hq.pr_comment_poll(self.inbox(self.node([self.review("r2", "bob", text="ship it, one nit")])),
                                  old, 2000, "2026-10-21")
        self.assertNotIn("approval_only", said["pending"][0]["evidence"])

    def test_an_empty_approval_opens_no_obligation_row(self):
        it = {"kind": "pr_comment", "priority": 2, "key": "k", "repo": "app", "why": "w",
              "evidence": {"slug": "acme/app", "pr": 7, "comments": [
                  {"id": "r1", "author": "alice", "state": "APPROVED", "snippet": ""}]}}
        self.assertEqual(hq.obligation_specs(it), [])
        it["evidence"]["comments"].append({"id": "c2", "author": "bob", "snippet": "rename this"})
        self.assertEqual([r["key"] for r in hq.obligation_specs(it)], ["gh:acme/app#7:c2"])

    def test_a_covered_approval_is_decided_once_at_the_poll_that_sees_it(self):
        threads = {"nodes": [_thread("TH1", "bob")]}
        data = copy.deepcopy(FIXTURE)
        data["remotes"] = {w["path"]: "https://github.com/acme/app" for w in data["worktrees"] if w.get("path")}
        data["inbox"] = self.inbox(self.node(reviewDecision="APPROVED"))
        state = {"baseline_ms": NOW}
        snapshot(data, state=state)  # the seed
        state["inbox_cache"]["ts"] = 0
        data["inbox"] = self.inbox(self.node([self.review("r1", "alice")], reviewDecision="APPROVED",
                                             openThreads=threads))
        snap = snapshot(data, state=state)
        self.assertEqual([i["kind"] for i in items(snap) if "#7" in i["why"]], ["open_threads"])
        self.assertEqual(state["pr_comments"]["pending"], [])  # dropped from the store, not only hidden
        state["inbox_cache"]["ts"] = 0
        data["inbox"] = self.inbox(self.node([self.review("r1", "alice")], reviewDecision="APPROVED"))
        snap = snapshot(data, state=state)  # the thread is resolved: the approval never comes back
        self.assertEqual([i for i in items(snap, "pr_comment")], [])
        state["inbox_cache"]["ts"] = 0
        data["inbox"] = self.inbox(self.node([self.review("r1", "alice"), self.review("r9", "carol")],
                                             reviewDecision="APPROVED"))
        snap = snapshot(data, state=state)  # an uncovered approval is kept
        self.assertEqual([i["evidence"]["authors"] for i in items(snap, "pr_comment")], [["carol"]])

    def test_verdict_reviews_keep_an_approval_over_a_later_comment_unless_re_requested(self):
        n = {"latestReviews": {"nodes": [self.review("a", "alice", "COMMENTED", at="2026-10-22T10:00:00Z"),
                                         self.review("b", "bob", "COMMENTED")]},
             "latestOpinionatedReviews": {"nodes": [self.review("a0", "alice", "APPROVED")]}}
        got = {r["author"]["login"]: r["state"] for r in hq.verdict_reviews(n)}
        self.assertEqual(got, {"alice": "APPROVED", "bob": "COMMENTED"})
        n["reviewRequests"] = {"nodes": [{"requestedReviewer": {"login": "alice"}}]}
        got = {r["author"]["login"]: r["state"] for r in hq.verdict_reviews(n)}
        self.assertEqual(got["alice"], "COMMENTED")  # asked again: a new round, not a pass
        self.assertEqual(hq.verdict_reviews({"latestReviews": {"nodes": [self.review("x", "dan", "APPROVED")]}})[0]
                         ["state"], "APPROVED")  # an old cache without the field reads as before

    def test_change_request_key_and_summary_use_the_latest_verdict(self):
        n = _pr(5, reviewDecision="CHANGES_REQUESTED",
                latestReviews={"nodes": [self.review("c", "alice", "COMMENTED", at="2026-10-23T10:00:00Z")]},
                latestOpinionatedReviews={"nodes": [self.review("v", "alice", "CHANGES_REQUESTED",
                                                                at="2026-10-22T09:00:00Z")]})
        out = hq.inbox_items(self.inbox(n), {"acme/app": "app"}, {}, {})
        self.assertIn(("changes_requested", "#5@2026-10-22T09:00:00Z"), [(k, t) for k, _w, _y, _e, t in out])
        pr = hq.slim_pr_reviews({"number": 5, "latestReviews": [self.review("c", "alice", "COMMENTED")],
                                 "reviews": [{**self.review("v", "alice", "CHANGES_REQUESTED",
                                                            at="2026-10-22T09:00:00Z"), "body": "x" * 900},
                                             self.review("c", "alice", "COMMENTED", at="2026-10-23T10:00:00Z")]})
        self.assertEqual(set(pr["reviews"][0]), {"state", "submittedAt", "author"})  # bodies never reach pr_cache
        self.assertEqual(hq.summarize_pr(pr)["last_change_request"], "2026-10-22T09:00:00Z")
        old = {"number": 5, "latestReviews": [self.review("v", "alice", "CHANGES_REQUESTED")]}
        self.assertEqual(hq.summarize_pr(old)["last_change_request"], "2026-10-21T10:00:00Z")

    def test_thread_state_note_counts_only_unresolved_threads_and_never_says_zero_when_unknown(self):
        n = {"openThreads": {"nodes": [_thread("A", "github-actions"), _thread("B", "alice"),
                                       _thread("C", "me", resolved=True), {"isResolved": False}]}}
        short, full, ids = hq.thread_state_note(n, NOW)
        self.assertEqual((short, ids), ("threads: 2 of 3 unresolved", ["A", "B"]))
        self.assertIn("2 unresolved of 3 (alice 1, github-actions 1)", full)
        done = {"openThreads": {"nodes": [_thread("A", "github-actions", resolved=True)]}}
        self.assertEqual(hq.thread_state_note(done)[0], "threads: 0 of 1 unresolved")
        self.assertIn("all resolved", hq.thread_state_note(done)[1])
        self.assertEqual(hq.thread_state_note({})[0], "threads: unknown")
        self.assertEqual(hq.thread_state_note(n, NOW, fresh=False)[2], None)
        cap = {"openThreads": {"nodes": [_thread(f"T{i}", "bot") for i in range(50)]}}
        self.assertEqual(hq.thread_state_note(cap)[0], "threads: ≥50 of 50+ unresolved")
        self.assertEqual(hq.open_human_threads({"reviewDecision": "APPROVED", **n}, "me"),
                         [{"id": "B", "author": "alice", "url": "https://github.com/acme/app/pull/1#rB"}])

    def test_a_bot_review_item_carries_the_thread_count_of_the_inbox_it_is_read_with(self):
        data = copy.deepcopy(FIXTURE)
        data["remotes"] = {w["path"]: "https://github.com/acme/app" for w in data["worktrees"] if w.get("path")}
        bot = {"id": "cr1", "createdAt": "2026-10-21T10:00:00Z", "url": "u", "bodyText": "nit",
               "author": {"login": "coderabbitai"}}
        threads = [_thread(f"T{i}", "coderabbitai") for i in range(3)]
        data["inbox"] = self.inbox(self.node())
        state = {"baseline_ms": NOW}
        snapshot(data, state=state)
        state["inbox_cache"]["ts"] = 0
        data["inbox"] = self.inbox(self.node(comments={"nodes": [bot]}, openThreads={"nodes": threads}))
        (it,) = items(snapshot(data, state=state), "pr_bot_review")
        self.assertTrue(it["why"].startswith("threads: 3 of 3 unresolved · "), it["why"])
        self.assertEqual(it["evidence"]["unresolved_threads"], ["T0", "T1", "T2"])
        key = it["key"]
        state["inbox_cache"]["ts"] = 0
        data["inbox"] = self.inbox(self.node(comments={"nodes": [bot]}, openThreads={"nodes": [
            _thread(f"T{i}", "coderabbitai", resolved=True) for i in range(3)]}))
        (it,) = items(snapshot(data, state=state), "pr_bot_review")
        self.assertEqual((it["key"], it["why"][:28]), (key, "threads: 0 of 3 unresolved ·"))
        self.assertIn("review threads as of", it["next_step"])


class NoteIdsAndRecords(TempState):
    """Unique timeline ids; permission/schedule/one-off records stay out of the verdict queue."""

    def note(self, **kw):
        base = dict(text=None, rule=False, about=None)
        return json.loads(io_capture(lambda: hq.cmd_note(SimpleNamespace(**{**base, **kw}))).strip().splitlines()[-1])

    def test_same_text_same_second_and_a_crc_clash_get_distinct_ids(self):
        t0 = 1792500000_000
        a = hq.timeline("permission record, retire from queue", None, "verdict", ts_ms=t0)
        b = hq.timeline("permission record, retire from queue", None, "verdict", ts_ms=t0)
        self.assertNotEqual(a, b)
        legacy = {"ts": "2026-10-01T18:24:51+0000", "epoch": 1790878291, "kind": "cleanup", "text": "legacy row"}
        with hq.timeline_file().open("a") as f:  # a legacy row without a stored id: its id is computed on read
            f.write(json.dumps(legacy) + "\n")
        with mock.patch.object(hq, "entry_id", side_effect=lambda e: e.get("id") or "n000abc"):
            c = hq.timeline("follow-up F7 set", None, "followup")
        self.assertNotEqual(c, "n000abc")
        ids = [e["id"] for e in hq.read_timeline(3650, include_superseded=True)]
        self.assertEqual(len(ids), len(set(ids)), ids)

    def test_record_kinds_stay_out_of_the_verdict_queue(self):
        with mock.patch.object(hq, "correction_to_link", return_value=None):
            r = self.note(text="Rule: HQ asks before a paid check over $1", rule=True)
            p = self.note(text="Permission: approve curl to example.test once", rule=True, record="permission")
            o = self.note(text="One-off: the demo flag", rule=True, record="one-off")
        self.assertEqual(p.get("record"), "permission")
        rows = hq.read_timeline(3650, include_superseded=True)
        due = hq.rules_without_verdict(rows, hq.now_ms() + 30 * 86_400_000)
        self.assertEqual([e["id"] for e in due], [r["id"]])
        out = io_capture(lambda: hq.cmd_rule_changes(SimpleNamespace(since="30d", open=True, json=False)))
        self.assertIn(r["id"], out)
        self.assertNotIn(p["id"], out)
        self.assertNotIn(o["id"], out)
        self.assertIn("2 permission/schedule/one-off record(s) not in the queue", out)
        with self.assertRaises(SystemExit):
            self.note(text="x", record="schedule")


class AckSnapshotIds(TempState):
    """A watcher wake prints «(snapshot <id>)»; `ack --snapshot <id>` takes it. Every refusal is journalled."""

    def test_ack_of_the_id_a_watcher_wake_printed(self):
        data, _, _ = with_waiting_agent(PERMISSION_SCREEN)
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": NOW, "snapshots": {"5": []}, "last_snapshot_id": "5"}))
        hq._clock["now"] = NOW
        env = {"ORCA_PANE_KEY": SELF_PANE, "ORCA_TERMINAL_HANDLE": "term_self"}
        with mock.patch.dict(os.environ, env), mock.patch.object(hq, "load_policy", return_value=FULL_POLICY), \
                mock.patch.object(hq, "log_action"):
            kind, snap = hq.watch_loop(0, 0, 2, notify_user=False, src=Fixture(data), sleep=lambda s: None)
        self.assertEqual(kind, "fresh")
        sid = re.search(r"\(snapshot (\d+)\)", hq.brief(snap)).group(1)
        keys = [it["key"] for it in snap["attention"] if it["new"]]
        self.assertTrue(keys)
        out = []
        with mock.patch("builtins.print", out.append), mock.patch.object(hq, "log_action"):
            try:
                hq.cmd_ack(SimpleNamespace(snapshot=sid, force_unlinked=False))
            except SystemExit as e:  # another ack gate may refuse; «not found» is the bug
                self.assertNotIn("not found", str(e.code))
        st = hq.load_state()
        self.assertTrue(st["wake_snapshots"][sid])
        self.assertTrue(set(st["wake_snapshots"][sid]) <= set(keys))
        self.assertTrue(set(st["wake_snapshots"][sid]) <= set(st.get("acked") or {}))  # the ack went through
        self.assertEqual((st["last_snapshot_id"], list(st["snapshots"])), ("5", ["5"]))  # `snapshot` ids untouched
        self.assertTrue(all(st["last_items"][k].get("kind") for k in st["wake_snapshots"][sid]))

    def test_a_burst_of_wakes_never_drops_a_snapshot_id(self):
        st = {}
        hq.remember_snapshot(st, "A", ["a"])
        hq.remember_snapshot(st, "B", ["b"])
        for i in range(40):
            hq.remember_snapshot(st, f"w{i}", [f"k{i}"], "wake_snapshots")
        self.assertEqual(list(st["snapshots"]), ["A", "B"])
        self.assertEqual(len(st["wake_snapshots"]), hq.WAKE_SNAPSHOTS_KEPT)
        self.assertEqual(list(st["wake_snapshots"])[-1], "w39")

    def test_every_refusal_writes_one_ack_refused_row(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"snapshots": {}}))
        with self.assertRaises(SystemExit):
            hq.cmd_ack(SimpleNamespace(snapshot="9", force_unlinked=False))
        with mock.patch.object(hq, "ack_blockers", return_value=["k1"]):
            hq.STATE_FILE.write_text(json.dumps({"snapshots": {"s": ["k1"]}}))
            with self.assertRaises(SystemExit), mock.patch("builtins.print"):
                hq.cmd_ack(SimpleNamespace(snapshot="s", force_unlinked=False))
        rows = [json.loads(l) for l in hq.ACTIONS_LOG.read_text().splitlines()]
        ref = [(r["snapshot"], r["reason"], r.get("keys")) for r in rows if r.get("action") == "ack_refused"]
        self.assertEqual(ref, [("9", "snapshot not found", None), ("s", "new obligations unlinked", ["k1"])])


class TimelineFutureRows(TempState):
    """Rows dated in the future (a test leak or a bad clock) sort last in the timeline and would push every real row
    out of recall's last 25 under a future day heading: recall hides them with one count line, never silently;
    read_timeline itself is unchanged."""

    def setUp(self):
        super().setUp()
        hq._clock["now"] = NOW
        self.addCleanup(hq._clock.__setitem__, "now", None)
        hq.timeline("real event of the last hour", "app", ts_ms=NOW - 3_600_000)
        self.ahead_ms = NOW + 11 * 86_400_000
        for _ in range(30):
            hq.timeline("follow-up F1 closed on its own: 14 days past", None, "followup", ts_ms=self.ahead_ms)

    def recall(self):
        return io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=5, no_deja=True, full=True)))

    def test_recall_keeps_the_real_row_and_counts_the_hidden_future_rows(self):
        part = self.recall().split("## Timeline", 1)[1]
        self.assertIn("real event of the last hour", part)
        self.assertNotIn("closed on its own", part.split("hidden", 1)[0])
        future_day = time.strftime("%a %d.%m", time.localtime(self.ahead_ms / 1000))
        self.assertNotIn(f"### {future_day}", part)
        self.assertIn("- 30 row(s) dated in the future hidden", part)

    def test_only_recall_hides_them_other_readers_and_their_own_date_see_every_row(self):
        self.assertEqual(len(hq.read_timeline(3)), 31)
        hq._clock["now"] = self.ahead_ms  # on their own date they are ordinary rows again
        rec = self.recall()
        self.assertIn("closed on its own", rec.split("## Timeline", 1)[1])
        self.assertNotIn("dated in the future hidden", rec)


class PollSources(TempState):
    """Every poll that records its sources appends one actions.log `poll_sources` row: by, pid, ok, failed (masked,
    ≤ POLL_ERR_CHARS), not_polled (asked but skipped: a fresh cache), poll_failed. recall «Last actions» and
    `hq.py log` skip these rows before their limit."""

    def rows(self):
        return [json.loads(l) for l in hq.ACTIONS_LOG.read_text().splitlines()
                if '"poll_sources"' in l] if hq.ACTIONS_LOG.exists() else []

    def inbox(self):
        return {"viewer": {"login": "me"}, "qa_members": [], "authored": {"nodes": []}, "requested": {"nodes": []},
                "merged": {"nodes": []}}

    def test_a_poll_carries_what_it_asked_and_what_each_source_answered_outside_the_public_snapshot(self):
        data = copy.deepcopy(FIXTURE)
        data["inbox"] = self.inbox()
        snap = snapshot(data, state={})
        poll = snap["_updates"]["poll"]
        self.assertEqual(poll["polled"]["gh_inbox"], "ok")
        self.assertEqual(poll["polled"]["orca"], "ok")
        self.assertEqual(poll["asked"], ["orca", "gh_inbox"])
        self.assertNotIn("poll", hq.public(snap))
        hq.poll_sources_row("snapshot", poll)
        row = self.rows()[0]
        self.assertEqual((row["by"], row["pid"]), ("snapshot", os.getpid()))
        self.assertIn("gh_inbox", row["ok"])
        self.assertEqual(row["failed"], {})
        self.assertNotIn("gh_inbox", row["not_polled"])

    def test_a_fresh_inbox_cache_reads_as_not_polled_and_an_error_as_failed(self):
        data = copy.deepcopy(FIXTURE)
        data["inbox"] = self.inbox()
        state = {"inbox_cache": {"ts": NOW, "data": self.inbox()}}  # fresh: no GitHub call this poll
        with mock.patch.object(Fixture, "inbox", side_effect=AssertionError("fetched again")):
            snap = snapshot(data, state=state)
        hq.poll_sources_row("watch", snap["_updates"]["poll"])
        data["inbox"] = {"error": "HTTP 502"}
        snap = snapshot(data, state={"inbox_cache": {"ts": 0, "data": self.inbox()}})
        hq.poll_sources_row("watch", snap["_updates"]["poll"])
        cached, failed = self.rows()
        self.assertIn("gh_inbox", cached["not_polled"])
        self.assertNotIn("gh_inbox", cached["ok"])
        self.assertEqual(failed["failed"], {"gh_inbox": "HTTP 502"})
        self.assertNotIn("gh_inbox", failed["not_polled"])

    def test_long_errors_are_masked_clipped_and_the_row_stays_small(self):
        token = "ghp_" + "a1B2c3D4e5" * 4
        long = f"HTTP 401: Bad credentials {token} " + "x" * 400
        poll = {"polled": {n: long for n in ("orca", "gh_inbox")}, "asked": ["orca", "gh_inbox"]}
        hq.poll_sources_row("watch", poll, failed=long)
        row = self.rows()[0]
        line = hq.ACTIONS_LOG.read_text().splitlines()[-1]
        self.assertNotIn(token, line)
        self.assertTrue(all(len(v) <= hq.POLL_ERR_CHARS for v in row["failed"].values()), row)
        self.assertLessEqual(len(row["poll_failed"]), hq.POLL_ERR_CHARS)
        self.assertLess(len(line.encode()), 600)
        self.assertEqual(hq.poll_err("token=abc123 and Bearer xyz"), "token=*** and Bearer ***")

    def test_orca_down_writes_a_row_also_before_it_raises_an_item(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        self.assertIsNone(hq.orca_down("orca: connection refused"))  # first failure: no item yet
        row = self.rows()[0]
        self.assertEqual(row["failed"], {"orca": "orca: connection refused"})
        self.assertIn("not polled", row["poll_failed"])

    def test_the_watcher_writes_one_row_per_poll_and_one_for_a_poll_that_raised(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hq.STATE_FILE.write_text(json.dumps({"baseline_ms": NOW}))
        snap = {"snapshot_id": "1", "generated_at": "", "first_run": False, "counts": {}, "attention": [],
                "workspaces": [], "errors": [], "self": {"working": None},
                "_updates": {"pr_cache": {}, "baseline_ms": NOW,
                             "poll": {"polled": {"orca": "ok"}, "asked": ["orca", "gh_inbox"]}}}
        calls = []

        def fake_collect(*a, **k):  # endless: a list side_effect runs out on a fast machine
            calls.append(1)
            if len(calls) == 2:
                raise KeyError("agents")
            return copy.deepcopy(snap)
        with mock.patch.object(hq, "collect", side_effect=fake_collect), \
                mock.patch.object(hq, "load_policy", return_value=FULL_POLICY):
            hq.watch_loop(0.03, 1, 2, notify_user=False, src=Fixture(FIXTURE), sleep=lambda s: None)
        rows = self.rows()
        polls = [r for r in rows if "poll_failed" not in r]
        self.assertTrue(polls)
        self.assertEqual((polls[0]["by"], polls[0]["ok"], polls[0]["not_polled"]), ("watch", ["orca"], ["gh_inbox"]))
        raised = [r for r in rows if "poll_failed" in r]
        self.assertEqual(len(raised), 1)
        self.assertIn("KeyError", raised[0]["poll_failed"])

    def test_recall_and_log_skip_poll_rows_before_their_limit(self):
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        for i in range(3):
            hq.log_action({"action": "note", "text": f"n{i}"})
        for _ in range(40):
            hq.poll_sources_row("watch", {"polled": {"orca": "ok"}, "asked": ["orca"]})
        tail = hq.actions_log_tail(2, hq.LOG_QUIET_ACTIONS)
        self.assertEqual([json.loads(l)["text"] for l in tail], ["n1", "n2"])
        self.assertEqual(len(hq.actions_log_tail(2)), 2)
        out = io_capture(lambda: hq.cmd_log(SimpleNamespace(limit=3)))
        self.assertNotIn("poll_sources", out)
        self.assertIn("n2", out)


class FieldWork(TempState):
    """HQ's own Edit/Write and ssh/psql calls per turn (turn_usage) and per day (stats)."""

    def test_turn_usage_counts_field_calls_once_per_tool_id(self):
        def rec(mid, blocks):
            return {"type": "assistant", "message": {"id": mid, "content": blocks,
                                                     "usage": {"input_tokens": 1, "output_tokens": 1}}}
        rows = [{"type": "user", "message": {"content": "go"}},
                rec("m1", [{"type": "tool_use", "id": "a", "name": "Edit", "input": {}}]),
                rec("m1", [{"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": "ssh host1 ls"}}]),
                rec("m2", [{"type": "tool_use", "id": "c", "name": "Bash", "input": {"command": "cd x && psql -c 1"}}]),
                rec("m2", [{"type": "tool_use", "id": "c", "name": "Bash", "input": {"command": "cd x && psql -c 1"}}]),
                rec("m3", [{"type": "tool_use", "id": "d", "name": "Bash", "input": {"command": "git status"}}])]
        p = self.tmp / "t.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in rows))
        u = hq.turn_usage(str(p))
        self.assertEqual(u["field_work"], {"edits": 1, "remote": 2})
        self.assertEqual(u["requests"], 3)

    def test_stats_prints_field_work_per_day(self):
        hq._clock["now"] = NOW
        self.addCleanup(hq._clock.__setitem__, "now", None)
        day = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(NOW / 1000 - 600))
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"ts": day, "action": "turn", "usage": {"input": 1, "output": 1},
                 "field_work": {"edits": 4, "remote": 3}, "field_work_flag": True},
                {"ts": day, "action": "turn", "usage": {"input": 1, "output": 1},
                 "field_work": {"edits": 1, "remote": 0}}]
        hq.ACTIONS_LOG.write_text("".join(json.dumps(r) + "\n" for r in rows))
        out = io_capture(lambda: hq.cmd_stats(SimpleNamespace(since="7d", include_test=False)))
        self.assertIn("5/3 (1)", out)


class ContextTokensIterations(unittest.TestCase):
    """The top-level usage of a message with an advisor call sums both executor passes (about 2x the real context);
    context_tokens reads usage.iterations[0]."""

    ADVISOR_USAGE = {
        "input_tokens": 4, "cache_creation_input_tokens": 2367, "cache_read_input_tokens": 482829,
        "output_tokens": 1815,
        "iterations": [
            {"type": "message", "input_tokens": 2, "output_tokens": 787, "cache_read_input_tokens": 241127,
             "cache_creation_input_tokens": 575},
            {"type": "advisor_message", "model": "advisor-model", "input_tokens": 240989, "output_tokens": 4803,
             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
            {"type": "message", "input_tokens": 2, "output_tokens": 1028, "cache_read_input_tokens": 241702,
             "cache_creation_input_tokens": 1792}]}

    def tokens(self, usage):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "s.jsonl"
            rows = [{"type": "user", "message": {"content": "go"}},
                    {"type": "assistant", "message": {"id": "m1", "usage": usage}}]
            f.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
            return hq.context_tokens(f)

    def test_an_advisor_message_reads_the_first_executor_pass(self):
        self.assertEqual(self.tokens(self.ADVISOR_USAGE), 2 + 241127 + 575)
        self.assertEqual(hq.usage_context(self.ADVISOR_USAGE), 241_704)

    def test_no_iterations_keeps_the_top_level_sum(self):
        flat = {k: v for k, v in self.ADVISOR_USAGE.items() if k != "iterations"}
        self.assertEqual(self.tokens(flat), 485_200)
        for odd in ([], None, "x", [None], ["x"]):  # an empty or malformed list never raises in the Stop hook
            self.assertEqual(self.tokens({**flat, "iterations": odd}), 485_200, odd)

    def test_a_single_pass_message_is_unchanged(self):
        one = {"input_tokens": 10, "cache_read_input_tokens": 990, "cache_creation_input_tokens": 0,
               "iterations": [{"type": "message", "input_tokens": 10, "cache_read_input_tokens": 990,
                               "cache_creation_input_tokens": 0}]}
        self.assertEqual(self.tokens(one), 1000)


class ShortWriteOutput(TempState):
    """Write commands print one short line per object by default (the CLI's --json gives the full JSON); `task close`
    and a result wake carry the task's report digest."""

    def setUp(self):
        super().setUp()
        hq._clock["now"] = NOW
        self.addCleanup(hq._clock.__setitem__, "now", None)
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

    def report(self, tid, text):
        hq.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        (hq.REPORTS_DIR / f"{tid}.md").write_text(text)

    REPORT = ("# T7 scout\n\nlead line\n\n## Verdict\n\n- **Build it** behind a flag.\n- Cost is low.\n- third\n\n"
              "## Steps\n\nNEXT: decision for the user: ship the flag\nNEXT: followup 2026-10-25: check usage\n"
              "NEXT (replaces NEXT 2): followup 2026-10-27: check usage\nHQ-RESULT: done — old wording\n")

    def test_report_digest_reads_verdict_next_lines_and_prefers_the_recorded_result(self):
        self.report("T7", self.REPORT)
        d = hq.report_digest({"id": "T7", "result": "HQ-RESULT: done — final wording"})
        self.assertTrue(d[0].startswith("report T7: "))
        self.assertEqual([x for x in d if x.startswith("verdict:")], ["verdict: Build it behind a flag.",
                                                                       "verdict: Cost is low."])
        self.assertIn("NEXT 1: decision for the user: ship the flag", d)
        self.assertIn("NEXT 2 (replaced in the report): followup 2026-10-27: check usage", d)
        self.assertEqual(d[-1], "HQ-RESULT: done — final wording")
        self.assertEqual(hq.report_digest({"id": "T7"})[-1], "HQ-RESULT: done — old wording")
        self.assertLessEqual(sum(len(x) for x in d), hq.DIGEST_MAX_CHARS)
        self.assertEqual(hq.report_digest({"id": "T8"}), [])  # no report, no result: nothing
        self.assertEqual(hq.report_digest({"id": "T8", "result": "HQ-RESULT: blocked — x"})[0][:19],
                         "report T8: none at ")
        self.report("T9", "# T9\n\nonly a lead line\n")
        self.assertIn("verdict: only a lead line", hq.report_digest({"id": "T9"}))

    def test_task_close_short_and_json(self):
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T7": {"id": "T7", "status": "running", "title": "scout x",
                                                               "shape": "ship", "result": "HQ-RESULT: done — ok"}}}))
        self.report("T7", self.REPORT)
        out = io_capture(lambda: hq.cmd_task(SimpleNamespace(op="close", id="T7", outcome="done", note="read",
                                                             next=None, json=False)))
        self.assertEqual(out.splitlines()[0], "T7 done")
        self.assertIn("NEXT 1: decision for the user", out)
        self.assertNotIn('"title"', out)
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T8": {"id": "T8", "status": "running", "title": "y",
                                                               "shape": "ship"}}}))
        full = json.loads(io_capture(lambda: hq.cmd_task(SimpleNamespace(op="close", id="T8", outcome="done",
                                                                         note=None, next=None, json=True))))
        self.assertEqual((full["id"], full["title"]), ("T8", "y"))

    def test_decision_and_followup_short_lines(self):
        hq.STATE_FILE.write_text(json.dumps({}))
        body = [{"summary": "pick a milestone", "proposal": "set it"}]
        with mock.patch("sys.stdin", io.StringIO(json.dumps(body))):
            out = io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="open", id=None, outcome=None, note=None,
                                                                     lift_hold=None, json=False)))
        lines = out.strip().splitlines()  # the id line first and last; the inferred urgency is a hint between
        self.assertEqual((lines[0], lines[1]), ("decision 1 open · blocks",
                                                "hints for decision 1 (it WAS created, open; nothing here is a refusal):"))
        self.assertTrue(lines[-1].startswith("created: decision 1 (open;"), lines[-1])
        out = io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="close", id=1, outcome="done", note=None,
                                                                 owner_quote="go 1", json=False)))
        self.assertEqual(out.splitlines()[-1], "decision 1 done")
        base = dict(id=None, due=None, until=None, text=None, key=None, repo=None, note=None, all=False, json=False,
                    gate="external", evidence="the vendor answers by the end of the week")
        out = io_capture(lambda: hq.cmd_followup(SimpleNamespace(**{**base, "op": "add", "due": "2026-10-21",
                                                                     "text": "ping", "key": "k1"})))
        self.assertEqual(out.strip(), "F1 open · due 2026-10-21")
        out = io_capture(lambda: hq.cmd_followup(SimpleNamespace(**{**base, "op": "add", "due": "2026-10-22",
                                                                     "text": "ping", "key": "k1"})))
        self.assertEqual(out.strip(), "F1 open (reused: same key) · due 2026-10-22")
        out = io_capture(lambda: hq.cmd_followup(SimpleNamespace(**{**base, "op": "close", "id": 1})))
        self.assertEqual(out.strip(), "F1 done · due 2026-10-22")

    def test_send_out_short_only_for_a_delivered_send(self):
        short, full = SimpleNamespace(json=False), SimpleNamespace(json=True)
        ok = {"ok": True, "delivered": "yes", "receipt": {"x": 1}, "state_after": {"state": "working", "tool": "Bash"},
              "relay_error": "disk full"}
        self.assertEqual(hq.send_out(short, 0, ok), "delivered yes · agent state now working (Bash)\n"
                                                    "  relay_error: disk full")
        self.assertEqual(json.loads(hq.send_out(full, 0, ok))["receipt"], {"x": 1})
        refused = {"ok": False, "refused": "mid-turn"}
        self.assertEqual(json.loads(hq.send_out(short, 2, refused)), refused)
        q = {"ok": True, "queued": "relay:T7:1", "task": "T7", "note": "n"}
        self.assertTrue(hq.send_out(short, 0, q).startswith("queued for T7 (relay:T7:1)"))
        self.assertIn("did not move", hq.send_out(short, 0, {"ok": True, "delivered": "yes", "state_after": None}))

    def test_the_cli_defaults_to_short_and_json_restores_the_full_output(self):
        hq.STATE_FILE.write_text(json.dumps({}))
        for flag, want in (([], "F1 open · due 2026-10-21"), (["--json"], None)):
            with mock.patch.object(sys, "argv", ["hq.py", "followup", "add", "--due", "2026-10-21", "--text", "x",
                                                 "--key", "k", "--gate", "external", "--evidence",
                                                 "the vendor answers by then", *flag]):
                out = io_capture(hq.main)
            if want:
                self.assertEqual(out.strip(), want)
            else:
                self.assertEqual(json.loads(out), {"id": 1, "reused": True})

    def test_a_result_wake_carries_the_digest_and_brief_prints_it(self):
        hq.STATE_FILE.write_text(json.dumps({"tasks": {"T7": {"id": "T7", "result": "HQ-RESULT: done — ok"}}}))
        self.report("T7", self.REPORT)
        it = {"key": "task_done:wt:T7@1", "kind": "task_done", "priority": 1, "new": True, "repo": "app",
              "workspace": "ws", "why": "done", "worktree_id": "wt"}
        other = {**it, "key": "stuck:x", "kind": "stuck"}
        got = hq.with_result_digests([it, other])
        self.assertEqual(got[0]["digest"][0][:10], "report T7:")
        self.assertNotIn("digest", got[1])
        with mock.patch.object(hq, "load_state", side_effect=OSError("x")):
            self.assertEqual(hq.with_result_digests([it]), [it])  # a digest never stops a wake


class CoveringGrants(TempState):
    """`decision open` prints the rules, holds and recent done decisions that may already grant the ask; it never
    refuses, and `--ask-anyway` records why the user is asked regardless."""

    def setUp(self):
        super().setUp()
        hq._clock["now"] = NOW
        self.addCleanup(hq._clock.__setitem__, "now", None)
        hq.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

    def open(self, body, **kw):
        with mock.patch("sys.stdin", io.StringIO(json.dumps(body))):
            return json.loads(io_capture(lambda: hq.cmd_decision(SimpleNamespace(
                **{"op": "open", "id": None, "outcome": None, "note": None, "lift_hold": None, **kw}))))

    def test_a_recent_done_decision_and_a_rule_are_named_never_a_refusal(self):
        hq.STATE_FILE.write_text(json.dumps({"decisions": {"3": {
            "id": 3, "status": "done", "closed_ms": NOW - 86_400_000, "summary": "deploy the docs site after merge",
            "proposal": "deploy docs site", "owner_quote": "yes, deploy the docs site yourself"}}}))
        hq.timeline("Rule: merges of the docs site need no ask", None, "note", ts_ms=NOW - 3600_000,
                    extra={"rule": True})
        out = self.open([{"summary": "deploy the docs site now?", "proposal": "deploy docs site"}])
        lines = out[0]["possible_covering_grants"]
        self.assertTrue(any("3 (decision)" in x and "deploy the docs site yourself" in x for x in lines), lines)
        self.assertIn("--ask-anyway", out[0]["say"])
        again = self.open([{"summary": "deploy the docs site again?", "proposal": "deploy docs site"}],
                          ask_anyway="the site changed owner")
        self.assertNotIn("say", again[0])
        self.assertEqual(hq.load_state()["decisions"][str(again[0]["id"])]["ask_anyway"], "the site changed owner")

    def test_unrelated_asks_get_no_grant_lines(self):
        hq.STATE_FILE.write_text(json.dumps({"decisions": {"3": {
            "id": 3, "status": "done", "closed_ms": NOW - 86_400_000, "summary": "rename the billing table",
            "proposal": "rename it"}}}))
        out = self.open([{"summary": "pick a new logo colour", "proposal": "use blue"}])
        self.assertNotIn("possible_covering_grants", out[0])

    def test_briefs_ask_for_background_waits_and_scouts_append_their_report(self):
        base = {"id": "T7", "shape": "ship"}
        self.assertIn("never a foreground `sleep` loop", hq.keep_text(base))
        self.assertNotIn("heredoc appends", hq.keep_text(base))
        self.assertIn("heredoc appends", hq.keep_text({**base, "shape": "scout"}))


class FollowupNeedsGate(TempState):
    """A follow-up that defers names its gate; event gates keep a due follow-up quiet until they are met."""

    def fu(self, op, **kw):
        base = dict(op=op, id=None, due=None, text="check the vendor reply", key=None, repo=None, after=None,
                    unless=None, until=None, note=None, reason=None, all=False, gate=None, evidence=None,
                    decision=None, json=True)
        return json.loads(io_capture(lambda: hq.cmd_followup(SimpleNamespace(**{**base, **kw}))))

    def refused(self, op, **kw):
        with self.assertRaises(SystemExit) as e:
            self.fu(op, **kw)
        return str(e.exception.code)

    def test_future_date_without_a_gate_is_refused(self):
        self.assertIn("needs its gate", self.refused("add", due=hq.local_date(1)))
        self.assertFalse(hq.load_state().get("followups"))
        self.assertEqual(self.fu("add", due=hq.local_date())["id"], 1)  # today: no gate needed

    def test_after_later_today_needs_a_gate_too(self):
        nine = int(hq.dt.datetime.now().replace(hour=9, minute=0, second=0, microsecond=0).timestamp() * 1000)
        with mock.patch.dict(hq._clock, {"now": nine}):
            self.assertIn("later today at 11:00", self.refused("add", due=hq.local_date(), after="11:00"))
            self.assertEqual(self.fu("add", due=hq.local_date(), after="08:00")["id"], 1)  # already past

    def test_each_gate_form_is_stored_and_journalled(self):
        with hq.locked_state() as st:
            st["tasks"] = {"T5": {"id": "T5", "status": "running"}}
            st["decisions"] = {"9": {"id": 9, "status": "open", "summary": "pick a plan"}}
        self.fu("add", due=hq.local_date(2), gate="external", evidence="the vendor pays the bill first")
        self.fu("add", due=hq.local_date(2), gate="owner-date", evidence="the user said: on Monday", text="b")
        self.fu("add", due=hq.local_date(2), gate="after-task:t5", text="c")
        self.fu("add", due=hq.local_date(2), gate="after-pr:acme/app#7", text="d")
        self.fu("add", due=hq.local_date(2), gate="after-followup:F1", text="e")
        self.fu("add", due=hq.local_date(2), gate="after-decision:D9", text="f")
        fus = hq.load_state()["followups"]
        self.assertEqual({k: v for k, v in fus["3"]["gate"].items() if k != "since_ms"}, {"kind": "after-task", "ref": "T5"})
        self.assertTrue(fus["3"]["gate"]["since_ms"])  # event gates carry their start for the ceiling
        self.assertNotIn("since_ms", fus["1"]["gate"])
        self.assertEqual((fus["4"]["gate"]["ref"], fus["5"]["gate"]["ref"], fus["6"]["gate"]["ref"]),
                         ("acme/app#7", "F1", "9"))
        rows = [json.loads(l) for l in (self.tmp / "actions.log").read_text().splitlines()]
        self.assertEqual([r["gate"]["kind"] for r in rows if r.get("action") == "followup" and r.get("gate")],
                         ["external", "owner-date", "after-task", "after-pr", "after-followup", "after-decision"])
        self.assertIn("no such task", self.refused("add", due=hq.local_date(2), gate="after-task:T99"))
        self.assertIn("--evidence", self.refused("add", due=hq.local_date(2), gate="external", evidence="soon"))
        self.assertIn("give <owner/repo>#<n>", self.refused("add", due=hq.local_date(2), gate="after-pr:7"))
        self.assertIn("--gate is one of", self.refused("add", due=hq.local_date(2), gate="after-wave:x"))
        self.assertIn("needs its reference", self.refused("add", due=hq.local_date(2), gate="after-task"))

    def test_closed_referents_are_refused_do_it_now(self):
        with hq.locked_state() as st:
            st["decisions"] = {"9": {"id": 9, "status": "done", "summary": "x"}}
            st["followups"] = {"1": {"id": 1, "status": "done", "due": "2000-01-01", "text": "x"}}
        self.assertIn("already done: do it now", self.refused("add", due=hq.local_date(2), gate="after-decision:9"))
        self.assertIn("already closed", self.refused("add", due=hq.local_date(2), gate="after-followup:F1"))
        self.assertIn("no such follow-up", self.refused("add", due=hq.local_date(2), gate="after-followup:F7"))

    def test_snooze_to_a_later_date_needs_a_gate_and_names_the_batch_form(self):
        self.fu("add", due=hq.local_date())
        msg = self.refused("snooze", id=1, until=hq.local_date(2), reason="not yet")
        self.assertIn("needs its gate", msg)
        self.assertIn("followup snooze --id 12,14", msg)
        out = self.fu("snooze", id=1, until=hq.local_date(2), reason="vendor", gate="external",
                      evidence="the vendor answers on Monday")
        self.assertEqual(out["gate"]["kind"], "external")


class FollowupGateWait(TempState):
    """A gated follow-up stays out of the snapshot, recall and the graph only while its event is not there."""

    def fu(self, gate, **kw):
        return {"id": 1, "status": "open", "due": "2000-01-01", "text": "x", "gate": gate, **kw}

    def test_after_task_waits_while_open_and_surfaces_when_closed_or_gone(self):
        st = {"tasks": {"T1": {"status": "running"}}}
        self.assertEqual(hq.followup_gate_wait(st, self.fu({"kind": "after-task", "ref": "T1"})), "task T1 not closed")
        st["tasks"]["T1"]["closed_ms"] = 1
        self.assertIsNone(hq.followup_gate_wait(st, self.fu({"kind": "after-task", "ref": "T1"})))
        self.assertIsNone(hq.followup_gate_wait({"tasks": {}}, self.fu({"kind": "after-task", "ref": "T9"})))

    def test_missing_or_closed_referents_read_as_met(self):
        st = {"followups": {"2": {"id": 2, "status": "done"}}, "decisions": {"9": {"id": 9, "status": "declined"}}}
        for g in ({"kind": "after-followup", "ref": "F2"}, {"kind": "after-followup", "ref": "F7"},
                  {"kind": "after-decision", "ref": "9"}, {"kind": "after-decision", "ref": "77"}):
            self.assertIsNone(hq.followup_gate_wait(st, self.fu(g)), g)
        st["decisions"]["9"]["status"] = "open"
        self.assertEqual(hq.followup_gate_wait(st, self.fu({"kind": "after-decision", "ref": "9"})),
                         "decision 9 still open")

    def test_after_pr_waits_until_the_snapshot_learns_the_merge(self):
        f = self.fu({"kind": "after-pr", "ref": "acme/web-app#4331", "since_ms": NOW}, key="k")
        st = {"followups": {"1": f}}
        hq._clock["now"] = NOW
        self.assertEqual(hq.followup_gate_wait(st, f), "PR acme/web-app#4331 not merged")
        self.assertFalse(items(snapshot(state=st), "followup_due"))  # the fixture inbox has no merge
        data = {**FIXTURE, "inbox": _cond_inbox()}
        got = items(snapshot(data, state=st, with_inbox=True), "followup_due")
        self.assertIn("merged", st["followups"]["1"]["gate"]["met"])
        self.assertEqual(len(got), 1)
        self.assertNotIn("ceiling", got[0]["why"])
        hq._clock["now"] = None

    def test_date_gates_surface_on_their_date(self):
        for kind in ("external", "owner-date"):
            self.assertIsNone(hq.followup_gate_wait({}, self.fu({"kind": kind, "evidence": "vendor reply due"})))

    def test_event_gates_surface_after_the_ceiling_and_say_so(self):
        now = hq.now_ms()
        st = {"tasks": {"T1": {"status": "running"}}, "followups": {"1": {"id": 1, "status": "open"}},
              "decisions": {"9": {"id": 9, "status": "open"}}}
        for g in ({"kind": "after-task", "ref": "T1"}, {"kind": "after-pr", "ref": "o/r#1"},
                  {"kind": "after-followup", "ref": "F1"}, {"kind": "after-decision", "ref": "9"}):
            young = {"id": 2, "gate": {**g, "since_ms": now - 6 * 86_400_000}}
            old = {"id": 2, "gate": {**g, "since_ms": now - 8 * 86_400_000}}
            self.assertTrue(hq.followup_gate_wait(st, young), g)
            self.assertIsNone(hq.followup_gate_wait(st, old), g)
        legacy = {"id": 2, "created_ms": now - 8 * 86_400_000, "gate": {"kind": "after-task", "ref": "T1"}}
        self.assertIsNone(hq.followup_gate_wait(st, legacy))  # no since_ms: the follow-up's own age counts
        state = {"tasks": {"T1": {"id": "T1", "status": "running"}},
                 "followups": {"5": {"id": 5, "status": "open", "due": "2000-01-01", "text": "after T1",
                                     "gate": {"kind": "after-task", "ref": "T1", "since_ms": NOW - 8 * 86_400_000}}}}
        got = items(snapshot(state=state), "followup_due")
        self.assertIn("gate after-task:T1 not met, 7-day ceiling", got[0]["why"])
        state["tasks"]["T1"].update(status="done", closed_ms=NOW)
        self.assertNotIn("ceiling", items(snapshot(state=state), "followup_due")[0]["why"])
        hq._clock["now"] = None

    def test_recall_says_waits_and_an_event_gated_follow_up_fires_at_any_hour(self):
        with hq.locked_state() as st:
            st["tasks"] = {"T1": {"id": "T1", "status": "running"}}
            st["followups"] = {"1": {"id": 1, "status": "open", "due": hq.local_date(), "text": "after T1",
                                     "gate": {"kind": "after-task", "ref": "T1", "since_ms": hq.now_ms()}},
                               "2": {"id": 2, "status": "open", "due": "2000-01-01", "text": "plain"}}
        rec = io_capture(lambda: hq.cmd_recall(SimpleNamespace(limit=5, no_deja=True)))
        self.assertIn("F1 waits (task T1 not closed)", rec)
        self.assertIn("F2 DUE 2000-01-01", rec)
        f = {"id": 1, "due": "2026-11-23", "due_eff": "2026-11-23", "gate": {"kind": "after-task", "ref": "T5"}}
        self.assertTrue(hq.followup_due_now(f, "2026-11-23", "23:04"))
        self.assertTrue(hq.followup_due_now(f, "2026-11-23", "00:30"))
        self.assertFalse(hq.followup_due_now({**f, "gate": {"kind": "external"}}, "2026-11-23", "08:59"))
        self.assertTrue(hq.followup_due_now({**f, "gate": None}, "2026-11-23", "09:00"))


class FollowupDate(TempState):
    """A date only for a dated event: an agent-picked «tomorrow» is refused with the commands that pass."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(hq, "FOLLOWUP_REQUIRE_EVENT", True)
        p.start()
        self.addCleanup(p.stop)
        with hq.locked_state() as st:
            st["tasks"] = {"T5": {"id": "T5", "status": "running"}}
            st["decisions"] = {"8": {"id": 8, "status": "open", "summary": "renew the domain"}}

    def cli(self, op, *argv):
        args = hq.build_parser().parse_args(["followup", op, "--json", *argv])
        return json.loads(io_capture(lambda: args.fn(args)))

    def refused(self, op, *argv):
        with self.assertRaises(SystemExit) as e:
            self.cli(op, *argv)
        return str(e.exception.code)

    def test_tomorrow_without_an_event_is_refused_with_the_commands_that_pass(self):
        tomorrow = hq.local_date(1)
        for argv in ([], ["--due", hq.local_date()],  # «do it now» is the answer, not a follow-up for today
                     ["--due", tomorrow, "--gate", "external", "--evidence", "check after the next run, later on"]):
            msg = self.refused("add", "--key", "k", "--text", "check X", *argv)
            self.assertIn("A date only for a dated event", msg)
            self.assertIn("--gate after-task:T<n>", msg)
            self.assertNotIn("queue add", msg)  # the kit has no run queue yet
        self.assertFalse(hq.load_state().get("followups"))
        rows = [json.loads(l) for l in (self.tmp / "actions.log").read_text().splitlines()]
        self.assertTrue(any(r.get("refused") for r in rows if r.get("action") == "followup"))

    def test_every_route_the_refusal_names_passes(self):
        d = hq.local_date(2)
        ok = [["--gate", "after-task:T5"], ["--gate", "after-pr:o/r#7"], ["--gate", "after-decision:8"],
              ["--due", d, "--gate", "external", "--evidence", f"vendor call {d[8:]}.{d[5:7]}"],
              ["--due", d, "--gate", "owner-date", "--evidence", "the nightly export lands ~21:00 UTC"],
              ["--due", d, "--owner-quote", "remind me on Monday morning"]]
        for i, argv in enumerate(ok):
            self.assertIn("id", self.cli("add", "--key", f"k{i}", "--text", f"step {i}", *argv), argv)
        fus = hq.load_state()["followups"]
        self.assertEqual(fus["1"]["due"], hq.local_date())  # event gate: no --due needed
        self.assertEqual(fus["6"]["owner_quote"], "remind me on Monday morning")
        self.assertEqual(fus["6"]["gate"]["kind"], "owner-date")
        self.assertEqual(hq.followup_gate_wait(hq.load_state(), fus["3"]), "decision 8 still open")

    def test_the_named_date_must_be_the_due_date_not_any_date(self):
        d = hq.local_date(2)
        msg = self.refused("add", "--key", "k", "--text", "x", "--due", d, "--gate", "external",
                           "--evidence", "decision 8 open, permission 01.01")
        self.assertIn(f"does not name the date {d}", msg)
        msg = self.refused("add", "--text", "after the user logs in", "--gate", "external", "--evidence",
                           "the user logs in")
        self.assertIn("--gate external with no --due", msg)
        self.assertIn("--gate after-decision:<N>", msg)
        self.assertNotIn("None", msg)
        self.assertTrue(hq.followup_names_date("call on 24.11.2026", "2026-11-24"))
        self.assertTrue(hq.followup_names_date("deadline 2026-11-24", "2026-11-24"))
        self.assertFalse(hq.followup_names_date("permission 22.11", "2026-11-24"))

    def test_a_deferring_snooze_gets_the_same_rule(self):
        self.cli("add", "--key", "k", "--text", "check X", "--gate", "after-task:T5")
        msg = self.refused("snooze", "--id", "1", "--until", hq.local_date(2), "--reason", "not yet", "--gate",
                           "external", "--evidence", "waits for the vendor, some day")
        self.assertTrue(msg.startswith("followup snooze: --evidence does not name the date"), msg)
        self.assertIn("`hq.py followup snooze --id 1 --until <date>", msg)
        self.assertNotIn("snooze_until", hq.load_state()["followups"]["1"])
        d = hq.local_date(3)
        for argv in (["--until", d, "--reason", "vendor call", "--gate", "external", "--evidence",
                      f"vendor call {d[8:]}.{d[5:7]}"], ["--until", d, "--reason", "after T5", "--gate", "after-task:T5"],
                     ["--until", d, "--reason", "their date", "--owner-quote", "remind me on Thursday"],
                     ["--until", hq.local_date(), "--reason", "today, no gate"]):  # no deferral: no rule
            self.assertEqual(self.cli("snooze", "--id", "1", *argv)["id"], 1, argv)
        f = hq.load_state()["followups"]["1"]
        self.assertEqual((f["owner_quote"], f["snooze_until"]), ("remind me on Thursday", hq.local_date()))


class FollowupBatchSnooze(TempState):
    """`followup snooze --id a,b,c` checks the id-independent gate once instead of once per id."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(hq, "FOLLOWUP_REQUIRE_EVENT", True)
        p.start()
        self.addCleanup(p.stop)
        with hq.locked_state() as st:
            st["tasks"] = {"T5": {"id": "T5", "status": "running"}}
        for k in ("a", "b", "c"):
            args = hq.build_parser().parse_args(["followup", "add", "--json", "--key", k, "--text", f"check {k}",
                                                 "--gate", "after-task:T5"])
            io_capture(lambda: args.fn(args))

    def snooze(self, ids, *argv):
        args = hq.build_parser().parse_args(["followup", "snooze", "--id", ids, *argv])
        return io_capture(lambda: args.fn(args))

    def test_a_bad_gate_for_three_ids_is_one_refusal_row_and_nothing_snoozed(self):
        with self.assertRaises(SystemExit) as e:
            self.snooze("1,2,3", "--until", hq.local_date(2), "--reason", "not yet", "--gate", "external",
                        "--evidence", "waits for the vendor, some day")
        self.assertIn("checked once for F1, F2, F3: nothing snoozed", str(e.exception.code))
        rows = [json.loads(l) for l in (self.tmp / "actions.log").read_text().splitlines()]
        refused = [r for r in rows if r.get("action") == "followup" and r.get("refused")]
        self.assertEqual([r["ids"] for r in refused], [[1, 2, 3]])
        self.assertFalse(any(f.get("snooze_until") for f in hq.load_state()["followups"].values()))

    def test_a_passing_gate_snoozes_each_id_and_a_missing_one_is_named(self):
        self.snooze("1,F2", "--until", hq.local_date(2), "--reason", "after T5", "--gate", "after-task:T5")
        fus = hq.load_state()["followups"]
        self.assertEqual([fus[i].get("snooze_until") for i in "12"], [hq.local_date(2)] * 2)
        with self.assertRaises(SystemExit) as e:
            self.snooze("3,9", "--until", hq.local_date(2), "--reason", "after T5", "--gate", "after-task:T5")
        self.assertIn("F9: followup 9 not found", str(e.exception.code))
        self.assertEqual(hq.load_state()["followups"]["3"]["snooze_until"], hq.local_date(2))
        with self.assertRaises(SystemExit) as e:  # several ids are for snooze only
            hq.cmd_followup(SimpleNamespace(op="close", id=(1, 2), note="x"))
        self.assertIn("several ids work for snooze only", str(e.exception.code))
        self.assertEqual(hq.followup_id_arg("F12"), 12)
        self.assertEqual(hq.followup_id_arg("12,"), (12,))


class FollowupRecurring(TempState):
    """`followup add` refuses a recurring reminder (a cadence phrase, never a bare word); --recurring-ok keeps it."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(hq, "FOLLOWUP_REQUIRE_EVENT", True)
        p.start()
        self.addCleanup(p.stop)
        with hq.locked_state() as st:
            st["tasks"] = {"T5": {"id": "T5", "status": "running"}}

    def fadd(self, *argv):
        args = hq.build_parser().parse_args(["followup", "add", "--json", "--gate", "after-task:T5", *argv])
        try:
            return json.loads(io_capture(lambda: args.fn(args)))
        except SystemExit as e:
            return {"refused": str(e.code)}

    RECURRING = [
        "Daily anomaly check for the night before. After the scout reports: start the fix",
        "Access reminder EVERY 2 DAYS: read access-asks.md, refresh statuses",
        "Check the API balance each morning; if below $3 reopen the top-up ask",
        "Check weekly whether the mobile app renders the new widgets",
        "every day at 9 read the inbox", "daily at 09:00 check the import", "weekly on Mon recheck the crawl errors",
        "weekly on Monday recheck the crawl errors", "ping the vendor once a week until they answer"]
    ONE_OFF = [
        "find out why the export does not run daily", "check every PR from the list before the release",
        "daily standup notes: send the summary", "the daily report failed: find why",
        "check the weekly limit after the reset", "Read the count from the weekly crawl report",
        "rule from the user \"check once a month\" vs the weekly template",
        "the build goes red every Monday: one ship task drops the stale entries",
        "report daily on anomalies to the user once"]

    def test_the_phrase_matcher_both_ways(self):
        for t in self.RECURRING:
            self.assertIsNotNone(hq.followup_recurring_phrase(t), t)
        for t in self.ONE_OFF:
            self.assertIsNone(hq.followup_recurring_phrase(t), t)

    def test_refusal_names_the_alternatives_and_the_override(self):
        why = self.fadd("--text", "every day check the nightly import")["refused"]
        self.assertIn("\"every day\" is a recurring reminder", why)
        for want in ("scheduled job", "[schedules.<name>]", "--recurring-ok"):
            self.assertIn(want, why)
        self.assertFalse(hq.load_state().get("followups"))
        rows = [json.loads(l) for l in (self.tmp / "actions.log").read_text().splitlines()]
        self.assertEqual(rows[-1]["site"], "recurring")
        self.assertIn("id", self.fadd("--text", "find out why the export does not run daily"))

    def test_override_is_stored_journalled_and_a_template_is_refused(self):
        txt = "Access reminder EVERY 2 DAYS: read access-asks.md"
        self.assertIn("needs the real reason",
                      self.fadd("--text", txt, "--recurring-ok", "<why this repeat stays a follow-up>")["refused"])
        self.assertIn("needs the real reason", self.fadd("--text", txt, "--recurring-ok", "short")["refused"])
        ok = self.fadd("--text", txt, "--key", "access-asks", "--recurring-ok", "the user's rule; no schedule yet")
        self.assertEqual(hq.load_state()["followups"][str(ok["id"])]["recurring_ok"], "the user's rule; no schedule yet")
        again = self.fadd("--text", txt, "--key", "access-asks", "--recurring-ok", "the user's rule, re-added")
        self.assertTrue(again["reused"])
        rows = [json.loads(l) for l in (self.tmp / "actions.log").read_text().splitlines() if '"recurring_ok"' in l]
        self.assertEqual([r.get("status") for r in rows], ["open", "reused"])


class FollowupKeyHint(TempState):
    """A keyless add naming an object an open follow-up names gets one hint line: one object, one follow-up."""

    def setUp(self):
        super().setUp()
        with hq.locked_state() as st:
            st["tasks"] = {"T5": {"id": "T5", "status": "running"}}

    def add(self, *argv):  # short output (no --json), as HQ reads it
        args = hq.build_parser().parse_args(["followup", "add", "--gate", "after-task:T5", *argv])
        return io_capture(lambda: args.fn(args))

    def test_a_keyless_add_on_the_same_pr_prints_one_hint_line_with_the_key_that_updates_it(self):
        self.add("--key", "o/r#12", "--text", "check the review on o/r#12")
        out = self.add("--text", "after T5: o/r#12 needs the release note, see Q17")
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("F2 open"), out)  # the F-id line is unchanged and first
        hints = [l for l in lines if "key_hint" in l]
        self.assertEqual(len(hints), 1, out)
        self.assertIn("F1 also names o/r#12", hints[0])
        self.assertIn("`--key o/r#12` on an add updates F1", hints[0])
        self.assertIn("followup close --id 2", hints[0])
        self.assertEqual(len(hq.load_state()["followups"]), 2)  # a hint, never a refusal or a merge

    def test_no_hint_with_a_key_on_other_objects_or_on_a_too_common_task_id(self):
        self.add("--text", "follow T42 and decision 52")
        self.assertNotIn("key_hint", self.add("--key", "x", "--text", "T42 again"))
        self.assertNotIn("key_hint", self.add("--text", "T43 and o/r#9, #12, decision 53"))
        out = self.add("--text", "T42 once more")  # the newest open one naming T42 (F2) carries --key x
        self.assertIn("F2 also names T42", out)
        self.assertIn("`--key x` on an add updates F2", out)
        out = self.add("--text", "decision 52 answered?")  # F1 names it and has no key: the hint names the convention
        self.assertIn("F1 has no key; name follow-ups by their object (`--key d52`)", out)
        for i in range(hq.FOLLOWUP_OBJ_DF + 1):
            self.add("--key", f"k{i}", "--text", f"step {i} of T77")
        self.assertNotIn("key_hint", self.add("--text", "T77 wrap-up"))  # on > FOLLOWUP_OBJ_DF open ones: noise

    def test_only_exact_id_tokens_count_and_hq_pys_own_rows_are_never_named(self):
        self.assertEqual(hq.followup_key_objects("o/r#12, T42, decision 52, Q28, #45, ST5, T42"),
                         ["o/r#12", "Q28", "d52", "T42"])
        self.assertEqual(hq.followup_key_objects("acme/web-app#24"), ["acme/web-app#24"])
        self.assertEqual(hq.followup_key_objects("plain words, 23.11, 09:00"), [])
        self.assertEqual(hq.followup_key_objects("Decision 52. Q4, T5"), ["d52"])
        with hq.locked_state() as st:
            st["followups"] = {"1": {"id": 1, "status": "open", "due": hq.local_date(), "key": "relay-fallback:relay:T42:1",
                                     "relay": "relay:T42:1", "text": "relay to T42 not delivered (pane gone)"}}
            st["followup_seq"] = 1
        self.assertNotIn("key_hint", self.add("--text", "T42 needs a look"))


class RelayFallbackTiming(TempState):
    """A relay to a running task comes due now and closes with the task; one to an ended task opens no follow-up,
    and its text is journalled and printed by `task close`."""

    def queue(self, st, key, tid, line="use the staging DB", **kw):
        st.setdefault("thread_queue", {})[key] = {"task": tid, "kind": "relay", "status": "queued", "line": line,
                                                  "handle": "h1", "queued_ms": hq.now_ms(), **kw}

    def test_running_task_due_now_with_task_closed_unless_and_task_close_prints_it(self):
        with hq.locked_state() as st:
            st["tasks"] = {"T7": {"id": "T7", "status": "running", "title": "fix login"}}
            self.queue(st, "relay:T7:1", "T7")
            hq.relay_fall(st, "T7", ["relay:T7:1"], "its pane is gone", hq.now_ms())
            f = st["followups"]["1"]
        self.assertEqual((f["due"], f["unless"], f["relay"]), (hq.local_date(), "task_closed:T7", "relay:T7:1"))
        self.assertTrue(hq.followup_due_now(f))  # `after` is the fall time: due at once, not at the morning default
        self.assertIn("use the staging DB", "\n".join(hq.dossier_lines(hq.load_state(), "T7")))
        out = io_capture(lambda: hq.cmd_task(SimpleNamespace(op="close", id="T7", outcome="abandoned", note="x",
                                                             next=None, json=True)))
        got = json.loads(out)
        self.assertEqual([r["key"] for r in got["undelivered_relays"]], ["relay:T7:1"])
        self.assertIn("never reached the agent", got["relays_say"])
        st = hq.load_state()
        self.assertEqual(st["followups"]["1"]["status"], "done")
        self.assertTrue(st["thread_queue"]["relay:T7:1"]["close_shown"])
        out = io_capture(lambda: hq.cmd_task(SimpleNamespace(op="close", id="T7", outcome="abandoned", note="x",
                                                             next=None, json=True)))
        self.assertNotIn("undelivered_relays", json.loads(out))  # printed once

    def test_ended_task_opens_no_follow_up_and_the_condition_reads_task_state(self):
        with hq.locked_state() as st:
            st["tasks"] = {"T8": {"id": "T8", "status": "done"}}
            self.queue(st, "relay:T8:1", "T8")
            hq.relay_fall(st, "T8", ["relay:T8:1"], "its task is no longer running", hq.now_ms())
        st = hq.load_state()
        self.assertFalse(st.get("followups"))
        self.assertTrue(st["thread_queue"]["relay:T8:1"]["dossier"])
        c = hq.followup_condition
        self.assertEqual(c("task_closed:t8", {"tasks": st["tasks"]}, {}), "task T8 done")
        self.assertIsNone(c("task_closed:T8", {"tasks": {"T8": {"status": "running"}}}, {}))
        self.assertIsNone(c("task_closed:T9", {"tasks": {}}, {}))
        self.assertEqual(hq.valid_condition("task_closed:T8"), "task_closed:T8")
        with self.assertRaises(SystemExit):
            hq.valid_condition("task_closed:8")


class DecisionCloseRechecksFollowups(TempState):
    """A closed decision closes the follow-ups that carry it out when declined/obsolete and lists the rest."""

    def test_declined_closes_carriers_and_lists_linked_and_naming_ones(self):
        with hq.locked_state() as st:
            st["decisions"] = {"52": {"id": 52, "status": "open", "summary": "rotate the key"}}
            st["followups"] = {
                "1": {"id": 1, "status": "open", "due": "2000-01-01", "text": "do the rotation", "decision": 52},
                "2": {"id": 2, "status": "open", "due": "2000-01-01", "text": "unrelated",
                      "linked": [{"type": "decision", "id": 52}]},
                "3": {"id": 3, "status": "open", "due": "2000-01-01", "text": "after decision 52: tell the team"},
                "4": {"id": 4, "status": "open", "due": "2000-01-01", "text": "something else"}}
        out = io_capture(lambda: hq.cmd_decision(SimpleNamespace(op="close", id=52, outcome="declined", note="not now",
                                                                 owner_quote="no", json=True)))
        got = json.loads(out.strip().splitlines()[-1])
        self.assertEqual([x["id"] for x in got["followups_closed"]], [1])
        self.assertEqual([x["id"] for x in got["followups_check"]], [2, 3])
        fus = hq.load_state()["followups"]
        self.assertEqual([fus[i]["status"] for i in "1234"], ["done", "open", "open", "open"])

    def test_done_closes_nothing_and_add_and_rule_warn_about_the_same_object(self):
        st = {"followups": {"1": {"id": 1, "status": "open", "due": "2000-01-01", "text": "ship it", "decision": 52}}}
        fx = hq.decision_followups(st, {"id": 52}, "done", 1)
        self.assertEqual((fx.get("followups_closed"), [x["id"] for x in fx["followups_check"]]), (None, [1]))
        self.assertEqual(hq.followup_objects("acme/app#120, decision 52, Q17, deploy-api-prod"),
                         {"#120", "d52", "q17", "deploy-api-prod"})
        self.assertEqual(hq.name_stems("ask Maxwell. Monday: Robin and Bobby"), {"maksw", "bobby"})
        with hq.locked_state() as s:
            s["followups"] = {"1": {"id": 1, "status": "open", "due": "2000-01-01", "text": "Ask Morgan about acme/app#120"}}
            s["followup_seq"] = 1
        out = json.loads(io_capture(lambda: hq.cmd_followup(SimpleNamespace(
            op="add", id=None, due=hq.local_date(), text="acme/app#120 needs a rebase", key=None, repo=None,
            note=None, all=False, json=True))))
        self.assertEqual(out["similar_open"][0]["shared"], ["#120"])
        out = json.loads(io_capture(lambda: hq.cmd_note(SimpleNamespace(text="Morgan reviews all infra PRs",
                                                                        rule=True))))
        self.assertEqual([x["id"] for x in out["followups_related"]], [1])


class SlotInbox(TempState):
    """Input for a scheduled slot waits in slot-inbox/<name>.md and rides on the slot's prompt."""

    def test_a_non_empty_inbox_rides_on_the_fired_slot_prompt(self):
        sc = next(x for x in hq.SCHEDULES if not x.get("headless") and not x.get("local") and x.get("cron"))
        self.assertIsNone(hq.slot_inbox_note(sc["name"]))
        p = hq.slot_inbox_path(sc["name"])
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n  \n")
        self.assertIsNone(hq.slot_inbox_note(sc["name"]))  # blank: nothing to carry
        p.write_text("- check the crawl errors\n- one parked line\n")
        self.assertIn("2 line(s)", hq.slot_inbox_note(sc["name"]))
        at = int(hq.cron_slot(sc["cron"], hq.now_ms()).timestamp() * 1000) + 60_000  # a minute after its slot
        _, upd = hq.schedule_items({"baseline_ms": 1}, at)  # the first poll records the fired slot
        got, _ = hq.schedule_items({"baseline_ms": 1, "schedules": upd}, at)
        mine = [i for i in got if i["name"] == sc["name"]]
        self.assertEqual(len(mine), 1)
        self.assertIn("slot inbox", mine[0]["prompt"])


class FollowupCheckAdd(TempState):
    """`followup add --check`: an allowlisted read command stored as argv, and an --expect that is not too broad."""

    def add(self, *argv):
        args = hq.build_parser().parse_args(["followup", "add", "--json", "--due", hq.local_date(), "--text",
                                             "is it merged", *argv])
        try:
            return json.loads(io_capture(lambda: args.fn(args)))
        except SystemExit as e:
            return {"refused": str(e.code)}

    def test_allowed_shapes_are_stored_as_canonical_argv(self):
        ok = [("gh pr view 12 --json state --repo acme/app", ["gh", "pr", "view", "12", "--json", "state", "--repo",
                                                              "acme/app"]),
              ("gh pr view https://github.com/acme/app/pull/12 --json state,mergedAt --jq .state",
               ["gh", "pr", "view", "https://github.com/acme/app/pull/12", "--json", "state,mergedAt", "--jq", ".state"]),
              ("gh run view 991 --json conclusion --repo=acme/app", ["gh", "run", "view", "991", "--json", "conclusion",
                                                                     "--repo", "acme/app"]),
              ("python3 /h/hq.py show T7 F9 --fields status", ["hq.py", "show", "T7", "F9", "--fields", "status"]),
              ("hq.py dossier acme/app#12 --days 7", ["hq.py", "dossier", "acme/app#12", "--days", "7"])]
        for i, (cmd, argv) in enumerate(ok):
            got = self.add("--key", f"k{i}", "--check", cmd, "--expect", "MERGED")
            self.assertIn("id", got, (cmd, got))
            self.assertEqual(hq.load_state()["followups"][str(got["id"])]["check"],
                             {"argv": argv, "expect": "MERGED", "expect_exit": 0})
        rows = [json.loads(l) for l in (self.tmp / "actions.log").read_text().splitlines()]
        self.assertEqual(rows[-1]["check"], ok[-1][1])

    def test_everything_else_is_refused_with_the_allowlist(self):
        for cmd in ("gh pr merge 12 --repo acme/app", "gh pr view 12 --repo acme/app", "gh pr view 12 --json state",
                    "gh pr view 12 --json state --repo acme/app --web", "gh pr view 12 13 --json state --repo a/b",
                    "gh pr view 12 --json state --repo a/b --jq '$ENV.HOME'", "gh api repos/a/b",
                    "hq.py followup close --id 1", "hq.py send --text x", "hq.py show T7 --json",
                    "hq.py dossier T7 F9", "hq.py show 'T7;rm'", "curl https://example.com", "",
                    "gh pr view 'unterminated"):
            msg = self.add("--check", cmd, "--expect", "MERGED").get("refused", "")
            self.assertIn("Allowed:", msg, cmd)
        self.assertFalse(hq.load_state().get("followups"))

    def test_expect_must_name_the_good_answer(self):
        for rx, why in (("", "required"), (".*", "empty string"), (".+", "any text"), (r"\S+|\s", "any text"),
                        ("(a+)+b", "nests a quantifier"), ("(", "not a valid regex")):
            msg = self.add("--check", "gh pr view 12 --json state --repo acme/app", "--expect", rx).get("refused", "")
            self.assertIn(why, msg, rx)
        self.assertIn("belong to --check", self.add("--expect", "x")["refused"])

    def test_hq_reads_are_never_write_commands(self):
        for sub in hq.FOLLOWUP_CHECK_HQ_READS:
            self.assertNotIn(sub, pipe_guard.WRITE)
            self.assertNotIn(sub, hq.BATCH_OPS)

    def test_a_text_that_reads_like_a_check_gets_the_hint_and_a_re_add_drops_the_check(self):
        got = self.add("--key", "k", "--check", "gh pr view 12 --json state --repo acme/app", "--expect", "MERGED")
        args = hq.build_parser().parse_args(["followup", "add", "--json", "--due", hq.local_date(), "--key", "k",
                                             "--text", "run gh pr view 12 and look"])
        out = json.loads(io_capture(lambda: args.fn(args)))
        self.assertEqual(out["check"], "dropped: this add has no --check")
        self.assertIn("one-command check", out["hint"])
        self.assertNotIn("check", hq.load_state()["followups"][str(got["id"])])


class FollowupCheckRun(TempState):
    """The parked watcher runs a due, gate-met --check once: matched → closed «check ok», else raised with the output."""

    def setUp(self):
        super().setUp()
        with hq.locked_state() as st:
            st["followups"] = {"1": {"id": 1, "status": "open", "due": "2000-01-01", "text": "is acme/app#12 merged",
                                     "check": {"argv": ["gh", "pr", "view", "12", "--json", "state", "--repo",
                                                        "acme/app"], "expect": "MERGED", "expect_exit": 0}}}
            st["followup_seq"] = 1

    def run_with(self, code, out, err=""):
        calls = []

        def proc(cmd, env, timeout=hq.FOLLOWUP_CHECK_TIMEOUT_S):
            calls.append((cmd, env))
            return code, out, err, False
        with mock.patch.object(hq, "followup_check_proc", proc):
            res = hq.run_followup_checks([1])
        return res, calls

    def test_a_match_closes_it_masks_secrets_and_the_brief_says_so_once(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "ghp_" + "a" * 30, "HOME": "/h/u"}):
            res, calls = self.run_with(0, '{"state":"MERGED"} token=abc123 ghp_' + "b" * 30)
        self.assertEqual(res[0]["status"], "ok")
        self.assertNotIn("GH_TOKEN", calls[0][1])  # gh runs with a minimal env
        self.assertTrue(calls[0][0][0].endswith("gh"))
        f = hq.load_state()["followups"]["1"]
        self.assertEqual(f["status"], "done")
        self.assertIn("check ok: check output, data", f["note"])
        self.assertNotIn("abc123", f["note"])
        self.assertNotIn("b" * 30, f["note"])
        st = hq.load_state()
        self.assertEqual(hq.followup_check_closed_lines(st, mark=True)[0][:22], "closed by a check: 1 (")
        self.assertEqual(hq.followup_check_closed_lines(st), [])
        self.assertEqual(self.run_with(0, "MERGED")[0], [])  # closed: never run again

    def test_a_miss_raises_the_item_with_the_output_and_never_reruns(self):
        res, _ = self.run_with(0, '{"state":"OPEN"}\n» forged line')
        self.assertEqual(res[0]["why"], "no match for --expect 'MERGED'")
        st = hq.load_state()
        self.assertEqual(st["followups"]["1"]["status"], "open")
        got = items(snapshot(state=st), "followup_due")
        self.assertIn("check failed: no match", got[0]["why"])
        self.assertIn('«{"state":"OPEN"} " forged line»', got[0]["why"])
        self.assertEqual(self.run_with(0, "MERGED")[0], [])  # one run per firing
        self.assertEqual(self.run_with(1, "MERGED", "boom")[0], [])
        hq._clock["now"] = None

    def test_pending_is_quiet_then_raised_after_the_wait_and_a_snooze_rearms_it(self):
        st = hq.load_state()
        snap = snapshot(state=st)
        self.assertEqual(items(snap, "followup_due"), [])
        self.assertEqual(snap["_updates"]["followup_check_due"], [1])
        self.assertTrue(st["followups"]["1"]["check_seen_ms"])
        later = {**FIXTURE, "now_ms": NOW + (hq.FOLLOWUP_CHECK_WAIT_MIN + 1) * 60_000}
        self.assertIn("did not run for 15 min", items(snapshot(later, state=st), "followup_due")[0]["why"])
        hq._clock["now"] = None
        self.assertEqual(hq.followup_recall_tag({}, {**st["followups"]["1"], "check_seen_ms": None,
                                                     "due_eff": "2000-01-01"}, hq.local_date()), "check runs ")
        self.run_with(1, "x")
        with hq.locked_state() as s:
            s["followups"]["1"]["check_run"]["status"] = "fail"
        io_capture(lambda: hq.cmd_followup(SimpleNamespace(op="snooze", id=1, until=hq.local_date(), note=None,
                                                           all=False, json=True)))
        self.assertNotIn("check_run", hq.load_state()["followups"]["1"])

    def test_an_event_gate_not_met_runs_nothing_and_a_dead_claim_is_raised(self):
        with hq.locked_state() as s:
            s["tasks"] = {"T5": {"id": "T5", "status": "running"}}
            s["followups"]["1"]["gate"] = {"kind": "after-task", "ref": "T5", "since_ms": hq.now_ms()}
        self.assertEqual(self.run_with(0, "MERGED")[0], [])
        f = {"check_run": {"status": "claimed", "claimed_ms": 1}}
        self.assertEqual(hq.followup_check_status(f, 1 + 60_000)[0], "pending")
        self.assertIn("returned no result", hq.followup_check_status(f, 1 + 600_000)[1])

    def test_the_stored_argv_is_rechecked_and_hq_reads_run_the_launcher(self):
        with hq.locked_state() as s:
            s["followups"]["1"]["check"]["argv"] = ["gh", "pr", "merge", "12"]
        res, calls = self.run_with(0, "MERGED")
        self.assertIn("no longer allowed", res[0]["why"])
        self.assertEqual(calls, [])
        with hq.locked_state() as s:
            s["followups"]["1"].update(check={"argv": ["hq.py", "show", "T7"], "expect": "done", "expect_exit": 0})
            s["followups"]["1"].pop("check_run")
        res, calls = self.run_with(0, "T7 done")
        self.assertEqual(calls[0][0][1:3], [str(hq.HQ_PY), "show"])
        self.assertEqual(res[0]["status"], "ok")

    def test_a_quiet_poll_drains_within_the_budget(self):
        with hq.locked_state() as s:
            for i in (2, 3):
                s["followups"][str(i)] = {**s["followups"]["1"], "id": i}
        clock = [0]

        def run(check):  # each check takes 30 s of the fake clock
            clock[0] += 30
            return {"status": "ok", "exit": 0, "out": "MERGED", "note": "check ok"}
        with mock.patch.object(hq.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(hq, "followup_check_execute", run):
            res = hq.run_followup_checks([1, 2, 3], limit=3, budget_s=50)
        self.assertEqual([r["id"] for r in res], [1, 2])  # the third waits for the next poll


class FollowupAckScope(TempState):
    """Only an owner-bound due follow-up blocks `ack`; the exits are close, snooze, link, or --force-unlinked."""

    def setUp(self):
        super().setUp()
        hq.STATE_FILE.write_text(json.dumps({
            "snapshots": {"s1": []}, "last_snapshot_id": "s1",
            "tasks": {"T7": {"id": "T7", "status": "running", "title": "x"}},
            "followups": {"1": {"id": 1, "status": "open", "due": "2000-01-01", "text": "own reminder", "key": "own"},
                          "2": {"id": 2, "status": "open", "due": "2000-01-01", "text": "asked for this",
                                "owner_quote": "remind me on Monday"}}}))

    def ack(self, **kw):
        try:
            return 0, json.loads(io_capture(lambda: hq.cmd_ack(SimpleNamespace(snapshot=None, **kw))))
        except SystemExit as e:
            return e.code, None

    def test_owner_bound_blocks_own_reminder_does_not(self):
        self.assertTrue(hq.followup_owner_bound({"gate": {"kind": "external"}}))
        self.assertTrue(hq.followup_owner_bound({"linked": [{"type": "decision", "id": 3}]}))
        for f in ({"after": "10:00"}, {"decision": 7}, {"gate": {"kind": "owner-date"}},
                  {"linked": [{"type": "decision", "id": 9}]}):  # a dead decision link still counts
            self.assertTrue(hq.followup_owner_bound(f), f)
        # quote marks in the text alone are not the user's words: only --owner-quote is
        self.assertFalse(hq.followup_owner_bound({"text": "«quoted» words alone", "gate": {"kind": "after-task"}}))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as e:
            hq.cmd_ack(SimpleNamespace(snapshot=None))
        self.assertEqual(e.exception.code, 2)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["refused"], "due follow-ups not handled")
        self.assertEqual([l[:3] for l in out["followups"]], ["F2 "])
        self.assertIn("followup link --id N --task T|--decision D", out["followups_due"])
        rows = [json.loads(l) for l in (self.tmp / "actions.log").read_text().splitlines()]
        self.assertEqual(rows[-1]["followups"], [2])

    def test_a_link_to_a_running_task_unblocks_and_force_journals(self):
        def link(*argv):
            a = hq.build_parser().parse_args(["followup", "link", "--id", "2", *argv])
            return io_capture(lambda: a.fn(a))
        for bad in (["--task", "T9"], [], ["--task", "T7", "--decision", "4"], ["--decision", "4"]):
            with self.assertRaises(SystemExit):
                link(*bad)
        self.assertEqual(link("--task", "7").strip(), "F2 open · linked task T7 · due 2000-01-01")
        self.assertEqual(hq.load_state()["followups"]["2"]["linked"][0]["id"], "T7")
        self.assertEqual(self.ack()[1]["acked"], 0)
        with hq.locked_state() as st:
            st["tasks"]["T7"]["status"] = "done"  # the link is no longer live: it blocks again
        self.assertEqual(self.ack()[0], 2)
        code, out = self.ack(force_unlinked=True)
        self.assertEqual(out["forced_followups"], ["F2"])
        rows = [json.loads(l) for l in (self.tmp / "actions.log").read_text().splitlines()]
        self.assertTrue(any(r.get("action") == "ack_force_unlinked" and r.get("followups") == [2] for r in rows))

    def test_own_reminder_key_carries_today_so_it_returns_once_a_day(self):
        st = hq.load_state()
        snap = snapshot(state=st)
        keys = {i["workspace"]: i["key"] for i in items(snap, "followup_due")}
        self.assertEqual(keys["Follow-up F1"], "followup_due:followup:1:" + hq.local_date())
        self.assertEqual(keys["Follow-up F2"], "followup_due:followup:2:2000-01-01")

    def test_an_undelivered_relay_blocks_until_linked_to_its_running_task(self):
        with hq.locked_state() as st:
            st["followups"] = {}
            st["thread_queue"] = {"k1": {"status": "queued", "line": "use the new key", "task": "T7"}}
            hq.relay_fall(st, "T7", ["k1"], "pane busy", hq.now_ms() - 60_000)
            n = next(iter(st["followups"]))
            st["followups"][n]["after"] = "00:00"  # due now, whatever the test clock says
            self.assertEqual([f["id"] for f in hq.followup_ack_blockers(st)], [int(n)])
            hq.followup_link(st["followups"][n], "task", "T7")
            self.assertEqual(hq.followup_ack_blockers(st), [])

    def test_batch_runs_followup_link_and_the_guard_counts_link_and_sweep_as_writes(self):
        self.assertEqual(pipe_guard.WRITE["followup"] >= {"link", "sweep"}, True)
        self.assertIn("link", hq.BATCH_OPS["followup"])
        self.assertNotIn("sweep", hq.BATCH_OPS["followup"])
        ops, errs = hq.batch_parse("followup link --id 2 --task T7\n")
        self.assertEqual((errs, ops[0]["op"]), ([], "link"))


class FollowupCloseWithTask(TempState):
    """`task close` closes its follow-ups; `followup sweep --linked-task-closed` does it for tasks closed earlier."""

    def setUp(self):
        super().setUp()
        d = "2000-01-01"
        fu = {"1": {"key": "t7-recheck"}, "2": {"key": "other", "linked": [{"type": "task", "id": "T7"}]},
              "3": {"key": "t7-asked", "owner_quote": "check it after"},
              "4": {"key": "t7-after", "gate": {"kind": "after-task", "ref": "T7"}},
              "5": {"key": "t7-later", "due": "2999-01-01"}, "6": {"key": "t7-routed"}, "8": {"key": "t8-x"}}
        for k, f in fu.items():
            f.update(id=int(k), status="open", text=f["key"], due=f.get("due", d))
        hq.STATE_FILE.write_text(json.dumps({"followups": fu, "followup_seq": 8, "tasks": {
            "T7": {"id": "T7", "status": "running", "title": "x"},
            "T8": {"id": "T8", "status": "done", "title": "y", "closed_ms": 5},
            "T9": {"id": "T9", "status": "running", "title": "z", "next": "followup:F6"}}}))

    def close(self, outcome, nxt='none:"nothing follows"'):
        a = hq.build_parser().parse_args(["task", "close", "--id", "T7", "--outcome", outcome, "--note", "x",
                                          "--next", nxt, "--json"])
        return json.loads(io_capture(lambda: a.fn(a)))

    def open_ids(self):
        return sorted(int(k) for k, f in hq.load_state()["followups"].items() if f["status"] == "open")

    def test_done_closes_key_and_link_and_keeps_the_rest(self):
        out = self.close("done")
        self.assertEqual(out["followups_closed"], ["F1", "F2"])
        self.assertEqual(self.open_ids(), [3, 4, 5, 6, 8])
        self.assertEqual(hq.load_state()["followups"]["1"]["note"], "closed with T7")

    def test_the_followup_this_close_names_as_next_stays_open(self):
        out = self.close("done", "followup:1")
        self.assertEqual(out["followups_closed"], ["F2"])
        self.assertIn(1, self.open_ids())

    def test_a_followup_added_after_the_tasks_result_stays_open(self):
        with hq.locked_state() as st:  # the watcher records the worker's HQ-RESULT line
            hq.merge_updates(st, {"pr_cache": {}, "baseline_ms": 0, "task_results": {
                "T7": {"line": "HQ-RESULT: done — ok", "ms": hq.now_ms() - 5000}}})
        a = hq.build_parser().parse_args(["followup", "add", "--key", "t7-recheck-after", "--text", "recheck it",
                                          "--due", hq.local_date()])
        io_capture(lambda: a.fn(a))
        new = next(f for f in hq.load_state()["followups"].values() if f["key"] == "t7-recheck-after")
        self.assertEqual(self.close("abandoned")["followups_closed"], ["F1"])
        self.assertEqual(hq.load_state()["followups"][str(new["id"])]["status"], "open")
        with hq.locked_state() as st:
            self.assertNotIn(new["id"], [f["id"] for f in hq.followup_sweep_rows(st, ["t#"])])
            st["followups"][str(new["id"])]["created_ms"] = 1  # made before the result: the sweep takes it
            self.assertIn(new["id"], [f["id"] for f in hq.followup_sweep_rows(st, ["t#"])])

    def test_abandoned_closes_only_the_key(self):
        self.assertEqual(self.close("abandoned")["followups_closed"], ["F1"])

    def test_sweep_dry_run_then_close(self):
        def sweep(**kw):
            a = SimpleNamespace(**{"op": "sweep", "id": None, "prefix": None, "linked_task_closed": True,
                                   "dry_run": False, **kw})
            return io_capture(lambda: hq.cmd_followup(a))
        with self.assertRaises(SystemExit):
            io_capture(lambda: hq.cmd_followup(SimpleNamespace(op="sweep", id=None, prefix=None,
                                                               linked_task_closed=False, dry_run=True)))
        self.assertEqual(sweep(dry_run=True).splitlines()[:2], ["would close 1", "F8 (T8) t8-x: t8-x"])
        self.assertEqual(sweep(prefix="zz").splitlines()[0], "closed 0")
        self.assertEqual(sweep(prefix="t#").splitlines()[0], "closed 1")
        self.assertEqual(self.open_ids(), [1, 2, 3, 4, 5, 6])
