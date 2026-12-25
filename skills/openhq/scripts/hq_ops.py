"""Local queue, pause, measurement and cost records. The engine owns state locking."""
import datetime
import json
import re
import time
import tomllib
from pathlib import Path

from plan_queue import plan

DAY = 86_400_000


# Where a login's five-hour window goes at its present pace. The horizon keeps early bursts out: in the first half hour
# of a window nearly every pace points past 100 %, and most of those windows never get there.
WALL_HORIZON_MIN = 120   # warn when the limit is at most this far away
WALL_START_PCT = 90      # a new agent belongs elsewhere when the login would stand here at its reset
BURN_WINDOW_MIN = 30     # the pace is measured over about this long
BURN_MIN_SPAN_MIN = 10   # two readings closer than this say nothing about the pace
READINGS_KEEP_MIN = 90


def reset_ms(value):
    """A `resets_at` (epoch seconds or ISO text) in ms, else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return int(value * 1000)
    try:
        return int(datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def note_reading(state, login, sample, now):
    """Keep one five-hour reading per login every two minutes: [ms, percent used, reset ms]."""
    if not sample or not isinstance(sample.get("five"), (int, float)):
        return False
    rows = state.setdefault("usage_readings", {}).setdefault(login, [])
    at = int(sample["sample"] / 1_000_000)
    if rows and at - rows[-1][0] < 120_000:
        return False
    rows.append([at, float(sample["five"]), reset_ms(sample.get("five_reset"))])
    rows[:] = [r for r in rows if now - r[0] <= READINGS_KEEP_MIN * 60_000]
    return True


def wall(rows, now):
    """{"used", "pace" (% per hour), "at_reset" (% then), "wall_min" (minutes to 100 %), "reset_min"} of a login, or
    None while the pace is unknown: too few or old readings, no reset time, a window that just began."""
    if len(rows or []) < 2:
        return None
    at, used, reset = rows[-1]
    if not reset or reset <= now or now - at > BURN_WINDOW_MIN * 60_000:
        return None
    same = [r for r in rows[:-1] if r[2] and abs(r[2] - reset) <= 300_000 and r[1] <= used
            and BURN_MIN_SPAN_MIN * 60_000 <= at - r[0] <= 2 * BURN_WINDOW_MIN * 60_000]
    if not same:
        return None
    first = min(same, key=lambda r: abs(at - r[0] - BURN_WINDOW_MIN * 60_000))
    pace = (used - first[1]) / ((at - first[0]) / 60_000)  # % per minute
    gone, left = (now - at) / 60_000, (reset - now) / 60_000
    here = min(100.0, used + pace * gone)
    return {"used": round(here), "pace": round(pace * 60, 1), "at_reset": round(here + pace * left),
            "wall_min": round((100 - here) / pace) if pace > 0 else None, "reset_min": round(left), "reset": reset}


def wall_near(w):
    """The login fills up before its reset, and soon."""
    return bool(w and w["wall_min"] is not None and w["wall_min"] < w["reset_min"] and w["wall_min"] <= WALL_HORIZON_MIN)


def wall_text(login, w):
    return (f"login {login}: {w['used']}% of the five-hour limit used, {w['pace']:g}% per hour; "
            + (f"full in about {w['wall_min']} min, reset in {w['reset_min']} min" if wall_near(w)
               else f"about {w['at_reset']}% at the reset in {w['reset_min']} min"))


def paused(state, now):
    p = state.get("pause")
    if not p or (p.get("until") and now >= p["until"]):
        return ""
    until = time.strftime(" until %Y-%m-%d %H:%M", time.localtime(p["until"] / 1000)) if p.get("until") else ""
    return f"PAUSED{until} — {p['reason']}"


def pause_relays(state, now):
    """Use normal task-bound delivery. Never type into a busy pane or replay expired stop requests."""
    label = paused(state, now)
    for k, q in list(state.get("thread_queue", {}).items()):
        if q.get("pause") and q["status"] == "queued" and not label:
            del state["thread_queue"][k]
    if not label:
        return
    for tid, task in state.get("tasks", {}).items():
        if task.get("status") != "running" or not task.get("handle") or task.get("dry_run"):
            continue
        key = f"pause:{state['pause']['at']}:{tid}"
        state.setdefault("thread_queue", {}).setdefault(key, {
            "task": tid, "handle": task["handle"], "repo": task.get("repo"), "kind": "relay",
            "line": "[from OpenHQ] PAUSED. Finish only the current step, then stop and wait for resume.",
            "queued_ms": now, "status": "queued", "reason": "Owner paused OpenHQ", "user_asked": True,
            "pause": True})


def decide(state, now, key, summary, proposal):
    decisions = state.setdefault("decisions", {})
    n = state.get("decision_seq", 0) + 1
    while str(n) in decisions:
        n += 1
    state["decision_seq"] = n
    decisions[str(n)] = dict(id=n, key=key, summary=summary, proposal=proposal, status="open",
                             kind="decide", urgency="later", opened_ms=now)
    return n


def age(state, conf, now, log):
    for key, row in state.get("backlog", {}).items():
        if row["status"] == "waiting" and now - row["created_ms"] >= DAY * conf.get("age_days", 14):
            n = decide(state, now, f"age:{key}", f"{key} · {row['text']}", "keep / drop / do now")
            row.update(status="review", decision=n, review_ms=now)
            log(dict(action="queue_review", id=key, decision=n))
        elif row["status"] == "review" and now - row["review_ms"] >= DAY * conf.get("grace_days", 7):
            d = state["decisions"].get(str(row["decision"]))
            if d and d["status"] == "open" and not (d.get("answered_ms") or d.get("touched_ms")):
                d.update(status="obsolete", closed_ms=now, note="No answer during the queue grace period")
                row.update(status="dropped", closed_ms=now)
                log(dict(action="queue_drop", id=key, reason="unanswered aging decision", decision=d["id"]))


def dispatch(state, conf, now):
    if paused(state, now):
        return []
    items = [dict(r, waited=(now - r["ready_ms"]) / 60000) for r in state.get("backlog", {}).values()
             if r["status"] == "ready"]
    if not items:
        return []
    running = [t for t in state.get("tasks", {}).values() if t.get("status") == "running" and not t.get("dry_run")]
    if conf.get("routes_file"):
        data = tomllib.loads(Path(conf["routes_file"]).expanduser().read_text())
        for pool in data["pool"].values():
            if path := pool.get("usage_file"):
                try:
                    f = Path(path).expanduser()
                    if abs(now / 1000 - f.stat().st_mtime) > 1800:
                        raise ValueError("stale login usage")
                    obj = json.loads(f.read_text())
                    pool.update(used_5h=obj["used_5h"], used_week=obj["used_week"])
                except (ValueError, KeyError, TypeError, OSError):
                    pool.update(used_5h=100, used_week=100)
    else:
        # Without gates HQ still batches, but must check its selected login before starting.
        data = dict(cap=100, batch_size=conf.get("batch_size", 5),
                    pool={"default": dict(used_5h=0, used_week=0)},
                    route={k: [dict(pool="default", executor="lead", per_hour_5h=0, per_hour_week=0)]
                           for k in ("strong", "cheap")})
    batches = plan(dict(data, items=items, running=running))
    for batch in batches:
        if not conf.get("routes_file"):
            for k in ("share_5h", "share_week"):
                batch.pop(k, None)
        if any(state["backlog"][i]["hours"] == 0 for i in batch["ids"]):
            batch["agent_hours"] = None
            batch.pop("share_week", None)
            batch.pop("share_5h", None)
    return batches


def verdict(rule, rows, actions, now):
    """A gate match is an opportunity, a refusal is an intervention. No observations means unknown."""
    gate = rule.get("gate")
    source = next((e.get("text") for e in rows if e.get("id") == rule.get("about")), None)
    repeats = sum(1 for e in rows if e.get("kind") == "correction" and e.get("id") != rule.get("about")
                  and rule["epoch"] <= e["epoch"] <= now / 1000
                  and (e.get("about") == rule["id"] or (source and e.get("text") == source)))
    hits = []
    for a in actions:
        if not gate or gate != (a.get("gate") or a.get("action")):
            continue
        if rule.get("repo") and a.get("repo") != rule["repo"]:
            continue
        try:
            stamp = time.mktime(time.strptime(a["ts"][:19], "%Y-%m-%dT%H:%M:%S"))
        except (ValueError, KeyError, TypeError):
            continue
        if rule["epoch"] <= stamp <= now / 1000:
            hits.append(a)
    refused = sum(bool(a.get("refused")) for a in hits)
    if any(a.get("false_positive") and a.get("refused") for a in hits):
        outcome = "hurt"
    elif refused and not repeats:
        outcome = "helped"
    elif hits and not refused and repeats:
        outcome = "none"
    else:
        outcome = "unclear"
    return dict(verdict=outcome, fired=len(hits), refused=refused, repeats=repeats)


def provenance(payload):
    if payload.get("pasted") or payload.get("pastedContents"):
        return "pasted"
    origin = payload.get("provenance")
    return origin if origin in ("typed", "dictated", "pasted") else "unknown"


def sensitive(text):
    return bool(re.search(r"\b(?:prod(?:uction)?|deploy|publish|merge|push|send|post|pay\w*|charge|billing|"
                          r"money|transfer|outbound|email|message|release)\b|[$€£]", text, re.I))


def cost(task, usage, keys, end):
    result = {}
    if usage and usage.get("requests"):
        result["tokens"] = sum(usage.get(k, 0) for k in keys)
    start = task.get("usage_start")
    if start and end and start["file"] == end["file"] and end.get("sample") != start.get("sample"):
        for k, label in (("pct", "week"), ("five", "5h")):
            if k in start and k in end and 0 <= start[k] <= end[k] <= 100 and (
                    start.get(k + "_reset") == end.get(k + "_reset")):
                result[label] = round(end[k] - start[k], 3)
    return result


def cost_text(record):
    c = record.get("cost", {})
    parts = [f"{c['tokens']:,} tokens"] if "tokens" in c else []
    parts += [f"{k} login +{c[k]:g}%" for k in ("5h", "week") if k in c]
    return " · ".join(parts) or "cost unknown"


def briefing(state, now):
    lines = [s for s in [paused(state, now)] if s]
    closed = sorted((t for t in state.get("tasks", {}).values() if t.get("closed_ms") and t.get("cost")),
                    key=lambda t: -t["closed_ms"])
    return lines + [f"{t['id']} · {cost_text(t)}" for t in closed[:3]]


def estimates_by_repo(state, repo):
    """Execution and handoff are elapsed times. Use measured agent time separately when supplied."""
    from plan_queue import estimates
    samples = []
    for t in state.get("tasks", {}).values():
        if t.get("repo") != repo or t.get("dry_run") or not t.get("phase_ms"):
            continue
        c = t.get("cost", {})
        samples.append(dict(repo=repo, kind=t.get("shape", "ship"), hours=t.get("agent_hours"),
                            share_5h=c.get("5h"), share_week=c.get("week"), human_wait_hours=t.get("human_wait_hours"),
                            **{k: v / 3600000 for k, v in t["phase_ms"].items()}))
    return {kind: estimates(samples, repo, kind) for kind in sorted({s["kind"] for s in samples})}
