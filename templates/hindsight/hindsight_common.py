"""Shared bits of the kit's Hindsight helpers (`hs` and `rebuild.py`): the config file, the REST call, the index age.

Config: ~/.config/openhq/hindsight.toml (every key optional; `hindsight.example.toml` next to this file):

    api = "http://127.0.0.1:8888"     # the Hindsight API (upstream's default port)
    bank = "openhq"                  # pinned installations use a dedicated service and the domain name
    memory_dirs = []                  # extra Claude Code memory dirs; the HQ home's own memory dir is always in
    deja = true                       # add what past sessions concluded (from deja) to the corpus
    deja_projects = []                # only recaps whose project contains one of these; empty = all
    start = ""                        # how `hs start` / `rebuild.py` bring the server up, e.g. "docker start hindsight"
    stop = ""                         # and stop it again, e.g. "docker stop hindsight"
"""
from __future__ import annotations

import datetime
import json
import os
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

if sys.version_info < (3, 11) and not os.environ.get("OPENHQ_REEXEC"):
    # tomllib needs 3.11+ (macOS ships 3.9 as python3): re-run once under the Python install.sh recorded.
    _f = Path.home() / ".config" / "openhq" / "python"
    _c = _f.read_text().strip() if _f.is_file() else shutil.which("python3.12") or shutil.which("python3.13")
    if _c and os.access(_c, os.X_OK) and os.path.realpath(_c) != os.path.realpath(sys.executable):
        os.environ["OPENHQ_REEXEC"] = "1"
        os.execv(_c, [_c, os.path.abspath(sys.argv[0]), *sys.argv[1:]])
    sys.exit("needs Python 3.11 or newer: rerun the kit's install.sh, or run it with python3.12")

import tomllib  # noqa: E402

# Share HQ's file gate without importing the engine or changing sys.path.
_DOMAIN_GATE = Path(__file__).resolve().parents[2] / "skills" / "openhq" / "scripts" / "hq_domain.py"
DOMAIN = runpy.run_path(str(_DOMAIN_GATE))["activate"]()

KIT_CONFIG = Path(os.environ.get("OPENHQ_CONFIG") or Path.home() / ".config" / "openhq")
STATE = Path(os.environ.get("OPENHQ_STATE") or Path.home() / ".local" / "state" / "openhq")
HS_STATE = STATE / "hindsight"  # rebuild.log, hashes.json
DEFAULTS = {"api": "http://127.0.0.1:8888", "bank": "openhq", "memory_dirs": [], "deja": True, "deja_projects": [],
            "start": "", "stop": ""}
STALE_H = 48


def config_file() -> Path:
    return Path(os.environ.get("HS_CONFIG") or KIT_CONFIG / "hindsight.toml").expanduser()


def load_config() -> dict:
    if DOMAIN and (DOMAIN.integrations.get("hindsight") is not True or
                   any(k in os.environ for k in ("HS_API", "HS_BANK", "HS_CONFIG"))):
        sys.exit("HQ domain gate: recall disabled or configuration override")
    cfg = dict(DEFAULTS)
    f = config_file()
    if f.exists():
        try:
            cfg.update(tomllib.loads(f.read_text()))
        except tomllib.TOMLDecodeError as e:
            raise SystemExit(f"{f}: not valid TOML ({e})")
    for k in ("api", "bank"):  # env wins over the file, for one-off runs and tests
        if os.environ.get(f"HS_{k.upper()}"):
            cfg[k] = os.environ[f"HS_{k.upper()}"]
    cfg["api"] = str(cfg["api"]).rstrip("/")
    if DOMAIN:
        if cfg["bank"] != DOMAIN.name:
            sys.exit("HQ domain gate: configure a private recall bank named for this domain")
        if DOMAIN.integrations.get("deja") is not True:
            cfg["deja"] = False
        for path in cfg.get("memory_dirs", []):
            DOMAIN.check_path(path)
    return cfg


class Down(Exception):
    """The Hindsight API does not answer."""


def call(cfg: dict, method: str, path: str, body=None, timeout: float = 300):
    """One REST call. `path` starts with / and is relative to the API root (e.g. /health, /v1/default/banks/x/stats)."""
    req = urllib.request.Request(cfg["api"] + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} from {method} {path}: {e.read().decode(errors='replace')[:300]}") from e
    except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
        raise Down(f"{cfg['api']} does not answer ({getattr(e, 'reason', e)})") from e


def bank_path(cfg: dict, rest: str = "") -> str:
    return f"/v1/default/banks/{urllib.parse.quote(cfg['bank'], safe='')}{rest}"


def up(cfg: dict) -> bool:
    try:
        call(cfg, "GET", "/health", timeout=5)
        return True
    except (Down, RuntimeError):
        return False


def run_cmd(cmd: str) -> int:
    """The configured start/stop command from hindsight.toml, split like a shell line but run without a shell."""
    if not cmd:
        return 1
    try:
        return subprocess.run(shlex.split(cmd)).returncode
    except (OSError, ValueError) as e:
        print(f"hs: `{cmd}` failed: {e}", file=sys.stderr)
        return 127


def index_age() -> str:
    """The age of the last successful rebuild (its `done` line in rebuild.log); a warning past 48 h or with none."""
    last = None
    try:
        for line in (HS_STATE / "rebuild.log").read_text().splitlines():
            if re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d done", line.strip()):
                last = line[:19]
    except OSError:
        pass
    if not last:
        return "WARNING: no successful rebuild yet (rebuild.log has no `done` line); check deja for newer facts"
    h = (datetime.datetime.now() - datetime.datetime.strptime(last, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600
    return f"index rebuilt {h:.0f} h ago" + (f" — WARNING: older than {STALE_H} h, check deja for newer facts"
                                             if h > STALE_H else "")


def tilde(p) -> str:
    s, h = str(p), str(Path.home())
    return "~" + s[len(h):] if s == h or s.startswith(h + "/") else s
