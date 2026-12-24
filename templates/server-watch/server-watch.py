#!/usr/bin/env python3
"""Server alarms without a computer of yours in the loop: cron runs this on a server, and it looks at other servers, at
sites and at its own disks. One message when a check has failed several times in a row, one when it works again.

    server-watch.py [--config /etc/server-watch/config.json]          one look at everything
    server-watch.py --test                                            send one test message, change nothing

A dead server cannot report its own death: let two servers watch each other. Setup: docs/server-alarms.md in OpenHQ.
Python 3.8 or newer, standard library only. The webhook address is a secret: it is read from a file and never printed.
"""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

OKS = 2  # good looks in a row before «works again»


def tcp(targets):
    """None when any host:port takes a connection, else the problem."""
    for target in [targets] if isinstance(targets, str) else targets:
        host, _, port = target.rpartition(":")
        try:
            socket.create_connection((host.strip("[]"), int(port)), timeout=6).close()
            return None
        except OSError:
            continue
    return "takes no connection"


def http(url, contains=None):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "server-watch"})
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read(65536).decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001 - an answer nobody can read is no answer
        return "answers with status %s" % e.code if hasattr(e, "code") else "does not answer"
    return None if contains is None or contains in body else "answers without the expected text"


def disk(path, max_percent):
    use = shutil.disk_usage(path)
    percent = 100 * use.used / (use.used + use.free)
    return None if percent <= max_percent else "is %d%% full" % percent


def look(check):
    if "tcp" in check:
        return tcp(check["tcp"])
    if "http" in check:
        return http(check["http"], check.get("contains"))
    return disk(check["disk"], check.get("max_percent", 90))


def config_problems(conf):
    errs, seen = [], set()
    for i, c in enumerate(conf.get("checks") or []):
        name = c.get("name")
        if not name or name in seen:
            errs.append("check %d needs a name of its own" % (i + 1))
        if sum(k in c for k in ("tcp", "http", "disk")) != 1:
            errs.append("%s: use one of tcp, http, disk" % (name or i + 1))
        if c.get("needs") and c["needs"] not in seen:
            errs.append("%s: needs %r, which is not an earlier check" % (name, c["needs"]))
        seen.add(name)
    if not seen:
        errs.append("no checks")
    send = conf.get("send") or {}
    if ("webhook_file" in send) == ("command" in send):
        errs.append("send: use webhook_file or command")
    return errs


def sender(send):
    """A function that sends one text and says whether it went out."""
    def go(text):
        try:
            if "command" in send:  # the text comes on stdin
                return subprocess.run(send["command"], input=text.encode(), timeout=30).returncode == 0
            with open(send["webhook_file"]) as f:
                url = f.read().strip()
            data = json.dumps({**(send.get("extra") or {}), send.get("field", "text"): text}).encode()
            req = urllib.request.Request(url, data, {"Content-Type": "application/json", "User-Agent": "server-watch"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return 200 <= r.status < 300
        except Exception as e:  # noqa: BLE001 - never the text of the error: it can hold the address
            print("not sent: %s" % type(e).__name__, file=sys.stderr)
            return False
    return go


def lasted(seconds):
    m = max(1, round(seconds / 60))
    return "%d min" % m if m < 60 else "%d h %d min" % divmod(m, 60)


def round_once(conf, state, now, send, save, probe=look):
    """Look at every check once. `state` keeps the counts and what was said; `save` runs after each sent message, so that
    a crash later in the round never sends it twice. A message that did not go out is tried again at the next look."""
    down = set()
    for c in conf["checks"]:
        name = c["name"]
        if c.get("needs") in down:
            down.add(name)  # what it stands on is down: that one speaks, this count stands still
            continue
        try:
            problem = probe(c)
        except Exception as e:  # noqa: BLE001 - one broken check never hides the others
            problem = "cannot be checked (%s)" % type(e).__name__
        s = state.setdefault(name, {"fails": 0, "oks": 0})
        if problem:
            down.add(name)
            if not s["fails"] and not s.get("told"):
                s["since"] = now
            s["fails"], s["oks"] = s["fails"] + 1, 0
            if s["fails"] >= conf.get("fails", 3) and not s.get("told"):
                text = "ALARM %s: %s %s, for %s." % (conf.get("name", socket.gethostname()), name, problem, lasted(now - s["since"]))
                if send(text + (" " + c["means"] if c.get("means") else "")):
                    s["told"] = True
                    save()
        else:
            s["oks"], s["fails"] = s["oks"] + 1, 0
            if s.get("told") and s["oks"] >= OKS and send("OK %s: %s works again after %s." % (
                    conf.get("name", socket.gethostname()), name, lasted(now - s["since"]))):
                s.pop("told")
                save()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Watch servers, sites and disks from this server.")
    ap.add_argument("--config", default="/etc/server-watch/config.json")
    ap.add_argument("--state", default="/var/lib/server-watch/state.json")
    ap.add_argument("--test", action="store_true", help="send one test message")
    a = ap.parse_args(argv)
    with open(a.config) as f:
        conf = json.load(f)
    if errs := config_problems(conf):
        print("config: " + "; ".join(errs), file=sys.stderr)
        return 2
    send = sender(conf["send"])
    if a.test:
        ok = send("TEST %s: server alarms work. Nothing is broken." % conf.get("name", socket.gethostname()))
        print("test message sent" if ok else "test message NOT sent")
        return 0 if ok else 1
    try:
        with open(a.state) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    state = state if isinstance(state, dict) else {}

    def save():
        os.makedirs(os.path.dirname(a.state) or ".", exist_ok=True)
        with open(a.state + ".tmp", "w") as f:
            json.dump(state, f)
        os.replace(a.state + ".tmp", a.state)
    save()  # a state that cannot be kept would send the same alarm at every look: stop here instead
    if conf.get("own_network") and tcp(conf["own_network"]):
        print("own network is down: nothing checked", file=sys.stderr)
        return 1
    round_once(conf, state, time.time(), send, save)
    save()
    return 0


if __name__ == "__main__":
    sys.exit(main())
