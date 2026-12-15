"""Offline batch and capacity planner. Read a single domain's TOML on stdin. Never launch agents."""
import json
import math
import statistics
import sys
import tomllib


def number(value, maximum):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= maximum:
        raise ValueError(f"expected a number in 0..{maximum}")
    return value


def estimates(samples, repo, kind):
    """Use nearest-rank p80 and median of observations for the same repo and step kind."""
    rows = [r for r in samples if r.get("repo") == repo and r.get("kind") == kind]
    out = {}
    for key in ("hours", "share_5h", "share_week", "human_wait_hours", "execution", "handoff"):
        values = sorted(number(r[key], 100000) for r in rows if r.get(key) is not None)
        if values:
            out[key] = {"n": len(values), "median": statistics.median(values),
                        "p80": values[math.ceil(0.8 * len(values)) - 1]}
    return out


def plan(data):
    # A route is one login/executor pair. Share the reservation across all routes of a login.
    cap = number(data["cap"], 100)
    gates = [number(data.get(k, cap), 100) for k in ("cap_5h", "cap_week")]
    wait = number(data.get("wait_minutes", 30), 30)
    size = data["batch_size"]
    if type(size) is not int or size < 1:
        raise ValueError("invalid batch_size")
    pools = {k: [number(v["used_5h"], 100), number(v["used_week"], 100)]
             for k, v in data["pool"].items()}
    buckets, seen = {}, set()
    for item in data["items"]:
        if item["id"] in seen or item["priority"] not in ("P1", "P2", "P3"):
            raise ValueError("duplicate id or unknown priority")
        seen.add(item["id"])
        if item.get("urgent") or item.get("owner_asked"):
            item = dict(item, priority="P1")
        if not item.get("ready", True):
            continue
        solo = item["priority"] == "P1" or item.get("big") or not item.get("batchable", False)
        key = (item["repo"], item["lane"], item["route"], item["id"] if solo else None)
        buckets.setdefault(key, []).append(item)
    result = []
    for (repo, lane, route, solo), items in sorted(buckets.items(), key=lambda pair: min(
            r["priority"] for r in pair[1])):
        items.sort(key=lambda r: r["priority"])
        for i in range(0, len(items), size):
            group = items[i:i + size]
            priority = group[0]["priority"]
            hours = sum(number(r["hours"], 10000) for r in group)
            row = dict(priority=priority, repo=repo, lane=lane, route=route, ids=[r["id"] for r in group],
                       agent_hours=round(hours, 2), status="hold")
            busy = next((t for t in data.get("running", []) if t["repo"] == repo), None)
            if busy:
                same = (busy.get("lane"), busy.get("route")) == (lane, route)
                if not solo and same and len(group) < size and max(r.get("waited", 0) for r in group) < wait:
                    row["status"] = "filling"
                elif not any(r.get("big") for r in group) and (same or priority == "P1"):
                    if not any(r.get("critical", True) for r in group) or busy.get("route") == "strong":
                        row.update(status="review with active session", task=busy["id"])
                result.append(row)
                continue
            preferred = data.get("default_login", {}).get(repo) if route != "cheap" else None
            for candidate in sorted(data["route"][route], key=lambda c: c["pool"] != preferred):
                pool = pools[candidate["pool"]]
                if candidate["executor"] != "lead" and any(r.get("critical", True) for r in group):
                    continue
                spend = [hours * number(candidate[key], 100) for key in ("per_hour_5h", "per_hour_week")]
                if all(used < gate and used + cost <= gate for used, cost, gate in zip(pool, spend, gates)):
                    pool[:] = [used + cost for used, cost in zip(pool, spend)]
                    row.update(status="proposal", pool=candidate["pool"], executor=candidate["executor"],
                               share_5h=round(spend[0], 2), share_week=round(spend[1], 2))
                    break
            result.append(row)
    return result


if __name__ == "__main__":
    try:
        print(json.dumps(plan(tomllib.load(sys.stdin.buffer)), indent=2))
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        sys.exit(f"Invalid queue input: {exc}")
