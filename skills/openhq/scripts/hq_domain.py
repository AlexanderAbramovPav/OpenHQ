"""One private OS home per domain. Check the installation pin before reading HQ data.

This is an application gate. The OS must isolate shells, subprocesses, other
agents, credentials, mounts and services. A different HOME string is not isolation.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tomllib
from pathlib import Path


class Denied(PermissionError):
    pass


def inside(root, path):
    return Path(path).expanduser().resolve().is_relative_to(root)


class Domain:
    def __init__(self, root, name, policy, hq):
        self.root, self.name, self.hq = root.resolve(), name, hq
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
            raise Denied("invalid domain pin")
        if policy.get("isolation", {"domain": name}) != {"domain": name}:
            raise Denied("policy domain mismatch")
        repos = policy.get("repo", {})
        if not isinstance(repos, dict) or not repos:
            raise Denied("declare the domain of every repo, including the HQ home")
        self.integrations = policy.get("integrations", {})
        if not isinstance(self.integrations, dict):
            raise Denied("invalid integration settings")
        self.repos = set()
        for repo, config in repos.items():
            if not isinstance(config, dict) or config.get("domain") != name:
                raise Denied("missing or foreign repo domain")
            self.repos.add(repo)
        self.check_repo(hq.name)

    def check_repo(self, repo):
        if repo not in self.repos:
            raise Denied("unregistered project in this domain")

    def check_path(self, path):
        if not path or not inside(self.root, path):
            raise Denied("path outside this domain")

    def worktrees(self, rows):
        for row in rows:
            self.check_repo(row.get("repo"))
            self.check_path(row.get("path"))

    def tool(self, event):
        cwd = Path(event["cwd"])
        if not cwd.is_absolute():
            raise Denied("missing absolute working directory")
        self.check_path(cwd)
        data = event["tool_input"]
        key = {"Read": "file_path", "Edit": "file_path", "Write": "file_path",
               "MultiEdit": "file_path", "NotebookEdit": "notebook_path",
               "Glob": "path", "Grep": "path"}[event["tool_name"]]
        raw = data.get(key, "." if key == "path" else "")
        if not isinstance(raw, str) or not raw or "\0" in raw:
            raise Denied("missing tool path")
        self.check_path(cwd / Path(raw).expanduser())
        if event["tool_name"] == "Glob":
            pattern = data["pattern"]
            if Path(pattern).is_absolute() or ".." in Path(pattern).parts or pattern.startswith("~"):
                raise Denied("use a relative glob inside the project")

    def audit(self, event, args):
        # Apply to Python reads of state, archives, reports, indexes and arbitrary
        # --file inputs too. Never search another account via a symlink.
        if event not in {"open", "os.listdir", "os.scandir", "sqlite3.connect"}:
            return
        path = args[0]
        if isinstance(path, int) or path in (None, ":memory:"):
            return
        p = Path(os.fsdecode(path)).resolve()
        if p.is_relative_to(self.root) or p == Path(os.devnull):
            return
        # System resources used by Python (imports, encodings, time zones).
        if any(p.is_relative_to(r) for r in SYSTEM):
            return
        raise Denied("file access outside this domain")


SYSTEM = tuple(Path(p).resolve() for p in (sys.base_prefix, "/usr/lib", "/usr/share", "/System", "/etc/localtime"))
MATCHER = "Read|Edit|Write|MultiEdit|NotebookEdit|Glob|Grep"
HOOK = 'sh "$HOME/.claude/hooks/hq-domain.sh"'


def load(*, required=False):
    """The pin selects a domain. A session variable can only assert it."""
    root = Path.home().resolve()
    cfg = root / ".config/openhq"
    pin = cfg / "domain"
    expected = os.environ.get("OPENHQ_DOMAIN")
    if not pin.exists() and not pin.is_symlink():
        if required or expected is not None:
            raise Denied("missing domain pin")
        return None
    if not inside(root, pin) or not inside(root, cfg / "home"):
        raise Denied("foreign kit configuration")
    name = pin.read_text().strip()
    if expected is not None and expected != name:
        raise Denied("session domain mismatch")
    hq = Path((cfg / "home").read_text().strip())
    if not hq.is_absolute() or not inside(root, hq / "policy.toml"):
        raise Denied("foreign HQ home")
    state = root / ".local/state/openhq"
    if os.getenv("OPENHQ_DRY_RUN") == "1":
        state /= "dry-run"
    for key, default in {"OPENHQ_CONFIG": cfg, "OPENHQ_HOME": hq, "OPENHQ_POLICY": hq / "policy.toml",
                         "OPENHQ_STATE": state}.items():
        if Path(os.getenv(key) or default).expanduser().resolve() != default.resolve() or not inside(root, default):
            raise Denied(f"{key} must use this domain's installation")
    scope = Domain(root, name, tomllib.loads((hq / "policy.toml").read_text()), hq)
    for k in ("CLAUDE_CONFIG_DIR", "OPENHQ_MEMORY_DIR", "OPENHQ_MEMORY_DIRS", "OPENHQ_RETRO_DIR"):
        if os.getenv(k):
            for path in os.environ[k].split(os.pathsep):
                scope.check_path(path)
    return scope


def activate():
    """Install once per entry point, before any corpus reads."""
    try:
        scope = load()
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(f"HQ domain gate: {exc}")
    if scope:
        sys.addaudithook(scope.audit)
    return scope


def main():
    try:
        scope = load(required="--required" in sys.argv)
        if scope:
            scope.tool(json.load(sys.stdin))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                          "permissionDecisionReason": "HQ domain gate refused the path, project or configuration."}}))


if __name__ == "__main__":
    main()
