#!/usr/bin/env python3
"""OpenHQ installer (run through install.sh, which picks a Python 3.11+).

Two kinds of files:
- kit files (skills, deny files, hooks): the kit owns them. An upgrade overwrites them; if you edited one, or a file
  was already there before the kit, it is first backed up to `<file>.bak-openhq-<time>`.
- your files (the HQ home, policy.toml, runbooks.md, the project-lead brief): written only when missing. When the kit's
  template changed and yours differs, the new template lands next to it as `<file>.kit-new`; yours is never touched.

Everything written is recorded in ~/.config/openhq/install.json, so a rerun is a no-op and `--uninstall` removes
exactly what the kit added (edited files of yours stay, backed-up originals come back).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

VERSION = "0.6.1"
SKIP = {"__pycache__", ".ruff_cache", ".pytest_cache", ".mypy_cache", ".DS_Store", "tests"}  # tests and their fixtures stay in the kit checkout


def sha(p: Path) -> str | None:
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return None


def tilde(p: Path | str) -> str:
    s, h = str(p), str(Path.home())
    return "~" + s[len(h):] if s == h or s.startswith(h + "/") else s


def home_problem(home: Path, installed: str | None) -> str | None:
    """Why `--home` must not be this folder, or None. The home holds your files and a git repo of its own."""
    if not home.is_absolute():
        return f"--home {home}: give an absolute path (or one starting with ~)"
    h = Path.home().resolve()
    r = home.resolve()
    if r == h or h.is_relative_to(r):
        return f"--home {tilde(home)} is your home folder or above it: pick a new folder, e.g. ~/openhq"
    for d in (h / ".claude", h / ".config", h / ".local", h / ".ssh", Path(__file__).resolve().parents[1]):
        if r == d or r.is_relative_to(d):
            return f"--home {tilde(home)} is inside {tilde(d)}: pick a folder of its own, e.g. ~/openhq"
    if not r.is_relative_to(h):
        return f"--home {tilde(home)} is outside your home folder"
    if r.exists() and not r.is_dir():
        return f"--home {tilde(home)} is a file"
    ours = installed and Path(installed).expanduser().resolve() == r
    if r.is_dir() and any(r.iterdir()) and not ours and not (r / "policy.toml").exists():
        return f"--home {tilde(home)} is not empty: pick a new or empty folder (the kit makes it a git repo)"
    return None


def walk(src: Path):
    for p in sorted(src.rglob("*")):
        if p.is_file() and not (set(p.relative_to(src).parts) & SKIP) and not p.name.endswith(".pyc"):
            yield p


def plan(kit: Path, home: Path) -> list[tuple[Path, Path, str]]:
    """(source, destination, kind) for every file; kind is 'kit' or 'user'."""
    h, claude = Path.home(), Path.home() / ".claude"
    out = []
    for name in ("openhq", "openhq-retro", "openhq-setup"):
        src = kit / "skills" / name
        out += [(p, claude / "skills" / name / p.relative_to(src), "kit") for p in walk(src)]
    briefs = kit / "templates" / "briefs"
    for p in walk(briefs):
        out.append((p, claude / "openhq" / p.name, "user" if p.suffix == ".md" else "kit"))
    for rule in ("root-cause-first.md", "advisor.md", "deja.md", "hindsight.md", "firecrawl.md", "context-mode.md", "browser-qa.md"):
        # imported into ~/.claude/CLAUDE.md only when the wizard says yes
        out.append((kit / "templates" / "claude" / rule, claude / "openhq" / rule, "kit"))
    hs = kit / "templates" / "hindsight"  # optional helpers: inert until you link `hs` or install the rebuild job
    out += [(p, claude / "openhq" / "hindsight" / p.relative_to(hs), "kit") for p in walk(hs)]
    bk = kit / "templates" / "backup"  # optional backup job: inert until you schedule it (docs/backup.md)
    out += [(p, claude / "openhq" / "backup" / p.relative_to(bk), "kit") for p in walk(bk)]
    sw = kit / "templates" / "server-watch"  # optional server alarms: you copy it to a server (docs/server-alarms.md)
    out += [(p, claude / "openhq" / "server-watch" / p.relative_to(sw), "kit") for p in walk(sw)]
    wd = kit / "templates" / "watchdog"  # optional watchdog LaunchAgent: inert until you load it (watching.md)
    out += [(p, claude / "openhq" / "watchdog" / p.relative_to(wd), "kit") for p in walk(wd)]
    out += [(p, claude / "hooks" / p.name, "kit") for p in walk(kit / "hooks")]
    src = kit / "templates" / "home"
    out += [(p, home / p.relative_to(src), "user") for p in walk(src)]
    assert all(d.is_relative_to(h) for _, d, _ in out)
    return out


class Installer:
    def __init__(self, args):
        self.a = args
        self.cfg = Path(os.environ.get("OPENHQ_CONFIG") or Path.home() / ".config" / "openhq")
        self.manifest_file = self.cfg / "install.json"
        self.m = self.load()
        self.ts = time.strftime("%Y%m%d-%H%M%S")
        self.counts: dict[str, int] = {}

    def load(self) -> dict:
        try:
            return json.loads(self.manifest_file.read_text())
        except (OSError, ValueError):
            return {"files": {}, "dirs": [], "backups": {}, "kit_new": [], "json_edits": [], "line_edits": [],
                    "hook_edits": []}

    def say(self, tag: str, msg: str):
        self.counts[tag] = self.counts.get(tag, 0) + 1
        if tag != "=" or self.a.verbose:
            print(f"{tag} {msg}")

    def mkdir(self, d: Path):
        missing = []
        while not d.exists():
            missing.append(d)
            d = d.parent
        for x in reversed(missing):
            if not self.a.dry_run:
                x.mkdir()
            if str(x) not in self.m["dirs"]:
                self.m["dirs"].append(str(x))

    def copy(self, src: Path, dst: Path):
        self.mkdir(dst.parent)
        if not self.a.dry_run:
            shutil.copyfile(src, dst)
            if os.access(src, os.X_OK):
                dst.chmod(0o755)

    def install(self):
        home = Path(self.a.home).expanduser()
        why = home_problem(home, self.m.get("home"))
        if why:
            sys.exit(f"openhq: {why}")
        fresh_home = not home.exists() or not any(home.iterdir())
        try:
            self._install(home, fresh_home)
        finally:
            self.save()  # a failure halfway still records what was written, so --uninstall can remove it

    def _install(self, home: Path, fresh_home: bool):
        files = self.m["files"]
        for src, dst, kind in plan(Path(self.a.kit), home):
            key, new, cur = str(dst), sha(src), sha(dst)
            rec = files.get(key)
            if cur is None:
                self.copy(src, dst)
                files[key] = {"kind": kind, "sha": new}
                self.say("+", tilde(dst))
            elif cur == new:
                files.setdefault(key, {"kind": kind, "sha": new, "preexisting": True})
                if rec and rec.get("sha") != new:
                    rec["sha"] = new
                self.say("=", tilde(dst))
            elif kind == "kit":
                if not rec or rec.get("sha") != cur:  # yours: edited, or there before the kit
                    bak = dst.with_name(f"{dst.name}.bak-openhq-{self.ts}")
                    if not self.a.dry_run:
                        shutil.copy2(dst, bak)
                    self.m["backups"].setdefault(key, str(bak))
                    self.say("!", f"{tilde(dst)} (yours backed up to {bak.name})")
                else:
                    self.say("~", f"{tilde(dst)} (upgraded)")
                self.copy(src, dst)
                files[key] = {**(rec or {}), "kind": kind, "sha": new}
            else:  # your file differs from the template: never overwrite it
                if rec and rec.get("sha") == cur and not rec.get("preexisting"):
                    self.copy(src, dst)  # still the kit's old template, untouched: upgrade it
                    rec["sha"] = new
                    self.say("~", f"{tilde(dst)} (template upgraded)")
                    continue
                if rec and rec.get("sha") == new and not rec.get("preexisting"):
                    self.say("=", f"{tilde(dst)} (yours; the kit's template has not changed)")
                    continue
                files.setdefault(key, {"kind": kind, "sha": None, "preexisting": True})
                kn = dst.with_name(dst.name + ".kit-new")
                if sha(kn) != new:
                    self.copy(src, kn)
                    if str(kn) not in self.m["kit_new"]:
                        self.m["kit_new"].append(str(kn))
                    self.say("»", f"{tilde(dst)} is yours; the kit's template is at {kn.name}")
                else:
                    self.say("=", f"{tilde(dst)} (yours; {kn.name} already there)")
        self.home_repo(home, fresh_home)
        self.write_config(home)
        print(self.summary())
        if not self.a.dry_run:
            print(f"\nNext: open Claude Code in {tilde(home)} and type /openhq-setup (or run the wizard with "
                  f"--answers, see README). HQ starts with `claude` in {tilde(home)}.")

    def home_repo(self, home: Path, fresh_home: bool):
        """Orca opens projects as git repos; the HQ home is one with a first commit. Only a folder the kit created
        (or found empty) gets `git init`: an existing folder of yours is never turned into a repo."""
        if (home / ".git").exists():
            return
        if not fresh_home and not self.m.get("home_git"):
            self.say("!", f"{tilde(home)} is not a git repo: run `git init` there before you add it to Orca")
            return
        self.say("+", f"{tilde(home)}: git init + first commit")
        if self.a.dry_run:
            return
        git = ["git", "-C", str(home)]
        # no signing, no hooks, a fixed identity: a global commit.gpgsign or a hook must not break the first commit
        ident = ["-c", "user.name=OpenHQ", "-c", "user.email=openhq@localhost", "-c", "commit.gpgsign=false",
                 "-c", "core.hooksPath=/dev/null"]
        try:
            subprocess.run([*git, "init", "-q"], check=True, capture_output=True)
            self.m["home_git"] = str(home / ".git")
            subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
            subprocess.run([*git, *ident, "commit", "-q", "--no-verify", "-m", "OpenHQ home (installed by openhq)"],
                           check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError) as e:
            err = getattr(e, "stderr", b"") or b""
            self.say("!", f"{tilde(home)}: git init/commit failed ({err.decode(errors='replace').strip()[:160] or e}); "
                          "run `git init && git add -A && git commit -m init` there yourself")

    def write_config(self, home: Path):
        vals = {"home": str(home), "python": self.a.python, "version": VERSION}
        for name, val in vals.items():
            p = self.cfg / name
            if (p.read_text().strip() if p.exists() else None) != val:
                self.mkdir(self.cfg)
                if not self.a.dry_run:
                    p.write_text(val + "\n")
                self.say("+", f"{tilde(p)} = {tilde(val)}")
        self.m.update(version=VERSION, home=str(home), python=self.a.python,
                      installed_at=self.m.get("installed_at") or time.strftime("%Y-%m-%dT%H:%M:%S"))

    def save(self):
        if self.a.dry_run:
            return
        self.mkdir(self.cfg)
        self.manifest_file.write_text(json.dumps(self.m, indent=1, ensure_ascii=False) + "\n")

    def summary(self) -> str:
        names = {"+": "added", "~": "upgraded", "!": "backed up + replaced", "»": "kept yours (.kit-new)",
                 "=": "unchanged", "-": "removed", "k": "kept (edited)", "r": "restored"}
        parts = [f"{n} {names[t]}" for t, n in self.counts.items()]
        return ("dry run: " if self.a.dry_run else "") + ", ".join(parts or ["nothing to do"])

    def uninstall(self):
        if not self.manifest_file.exists():
            print("openhq is not installed (no ~/.config/openhq/install.json)")
            return
        self.revert_settings()
        for e in reversed(self.m.get("line_edits") or []):  # newest first: each backup is then the state before it
            self.revert_line(e)
        for key, rec in sorted(self.m["files"].items()):
            p = Path(key)
            if rec.get("preexisting") or not p.exists():
                continue
            if sha(p) != rec.get("sha"):  # a kit file or yours, changed after the kit wrote it: yours now
                self.say("k", f"{tilde(p)} (you edited it)")
                rec["kept"] = True
                continue
            if not self.a.dry_run:
                p.unlink()
            self.say("-", tilde(p))
        for key, bak in (self.m.get("backups") or {}).items():
            if Path(key).exists():
                if Path(bak).exists():
                    self.say("k", f"{tilde(bak)} (your older version; {tilde(key)} was edited, so both stay)")
                continue
            if Path(bak).exists():
                if not self.a.dry_run:
                    shutil.move(bak, key)
                self.say("r", f"{tilde(key)} (your version, backed up when the kit replaced it)")
        for kn in self.m.get("kit_new") or []:
            if Path(kn).exists():
                if not self.a.dry_run:
                    Path(kn).unlink()
                self.say("-", tilde(kn))
        if self.m.get("home_git") and Path(self.m["home_git"]).exists():
            home = Path(self.m["home_git"]).parent
            left = [p for p in home.rglob("*") if p.is_file() and ".git" not in p.relative_to(home).parts]
            if not left:
                if not self.a.dry_run:
                    shutil.rmtree(self.m["home_git"])
                self.say("-", f"{tilde(self.m['home_git'])} (the home's git repo; nothing of yours left in it)")
            else:
                self.say("k", f"{tilde(home)} (still has your files)")
        for d in self.m.get("dirs") or []:  # bytecode Python wrote next to the kit's scripts and tests
            for pc in Path(d).glob("__pycache__"):
                if pc.is_dir() and not self.a.dry_run:
                    shutil.rmtree(pc, ignore_errors=True)
        for d in sorted(self.m.get("dirs") or [], key=len, reverse=True):
            p = Path(d)
            if p.is_dir() and not any(p.iterdir()) and not self.a.dry_run:
                p.rmdir()
        state = Path(os.environ.get("OPENHQ_STATE") or Path.home() / ".local" / "state" / "openhq")
        if self.a.purge_state and state.exists():
            if not self.a.dry_run:
                shutil.rmtree(state)
            self.say("-", f"{tilde(state)} (HQ state)")
        elif state.exists():
            print(f"HQ state kept: {tilde(state)} (rerun with --purge-state to delete it)")
        if not self.a.dry_run:
            if (self.cfg / "domain").exists():
                # Keep the operator's pin across reinstall and any private service configuration.
                for name in ("install.json", "home", "python", "version", "answers.toml", "retro.toml"):
                    (self.cfg / name).unlink(missing_ok=True)
                self.say("k", f"{tilde(self.cfg)} (domain pin)")
            else:
                shutil.rmtree(self.cfg, ignore_errors=True)
                self.say("-", tilde(self.cfg))
        print(self.summary())

    def revert_settings(self):
        """The wizard's settings edits (keys and hook entries), newest first across both kinds: each backup then
        holds exactly the state its revert returns to, so the file comes back byte for byte."""
        edits = [(e.get("at") or 0, i, self.revert_json, e) for i, e in enumerate(self.m.get("json_edits") or [])]
        edits += [(e.get("at") or 0, i, self.revert_hook, e) for i, e in enumerate(self.m.get("hook_edits") or [])]
        for _, _, revert, e in sorted(edits, key=lambda x: (x[0], x[1]), reverse=True):
            revert(e)

    def revert_json(self, e: dict):
        """Undo a settings edit the wizard made, only if the value is still the one it set."""
        p = Path(e["file"])
        try:
            d = json.loads(p.read_text())
        except (OSError, ValueError):
            return
        if d.get(e["key"]) != e["new"]:
            self.say("k", f"{tilde(p)} {e['key']} (you changed it since)")
            return
        if "old" in e:
            d[e["key"]] = e["old"]
        else:
            d.pop(e["key"], None)
        if not self.a.dry_run:
            self.write_or_restore(p, json.dumps(d, indent=2, ensure_ascii=False) + "\n", e.get("backup"),
                                  lambda b: json.loads(b) == d)
        self.say("r", f"{tilde(p)} {e['key']}")

    def revert_hook(self, e: dict):
        """Take out the one hook entry the wizard added to a settings file (matched by its command); every other hook
        stays as it is."""
        p = Path(e["file"])
        try:
            d = json.loads(p.read_text())
        except (OSError, ValueError):
            return
        hooks = d.get("hooks") or {}
        pre = hooks.get(e["event"]) or []
        kept = [{**m, "hooks": [h for h in m.get("hooks") or [] if h.get("command") != e["command"]]}
                for m in pre if isinstance(m, dict)]
        kept = [m for m in kept if m.get("hooks")]
        if kept == pre:
            return
        if kept:
            hooks[e["event"]] = kept
        else:
            hooks.pop(e["event"], None)
        if not hooks:
            d.pop("hooks", None)
        if not self.a.dry_run:
            self.write_or_restore(p, json.dumps(d, indent=2, ensure_ascii=False) + "\n", e.get("backup"),
                                  lambda b: json.loads(b) == d)
        self.say("r", f"{tilde(p)} {e['event']} hook {e['command']}")

    @staticmethod
    def write_or_restore(p: Path, text: str, backup: str | None, same):
        """Put the backup back verbatim when it holds exactly the reverted content (your formatting survives), and
        drop it; otherwise write the reverted content and leave the backup for you."""
        b = Path(backup) if backup else None
        try:
            if b and b.exists() and same(b.read_text()):
                shutil.move(str(b), p)
                return
        except ValueError:
            pass
        p.write_text(text)

    def revert_line(self, e: dict):
        p = Path(e["file"])
        try:
            lines = p.read_text().splitlines(keepends=True)
        except OSError:
            return
        keep = [ln for ln in lines if ln.rstrip("\n") != e["line"]]
        if keep != lines:
            if not self.a.dry_run:
                if any(ln.strip() for ln in keep) or e.get("existed"):
                    self.write_or_restore(p, "".join(keep), e.get("backup"), lambda b: b == "".join(keep))
                else:
                    p.unlink()
            self.say("r", f"{tilde(p)} (removed the kit's line)")


def update(kit: Path, argv: list[str], dry: bool):
    """`install.sh --update`: fast-forward the kit checkout, show what changed, then rerun the install from the new
    code. Your files (the HQ home, policy.toml, runbooks.md, memory) are handled as on any install: never overwritten;
    a changed template lands next to yours as `.kit-new`; an edited kit file is backed up first."""
    git = ["git", "-C", str(kit)]
    if subprocess.run([*git, "rev-parse", "--is-inside-work-tree"], capture_output=True).returncode != 0:
        sys.exit(f"openhq: {tilde(kit)} is not a git checkout: download the new release and run ./install.sh")
    if subprocess.run([*git, "status", "--porcelain", "--untracked-files=no"], capture_output=True,
                      text=True).stdout.strip():
        sys.exit(f"openhq: {tilde(kit)} has local changes: commit or stash them, then rerun --update")
    old = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    if dry:
        subprocess.run([*git, "fetch", "-q"], check=False)
        rng = [f"{old}..@{{u}}"]
    else:
        r = subprocess.run([*git, "pull", "--ff-only", "-q"], capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit(f"openhq: git pull failed: {(r.stderr or r.stdout).strip()[:300]}")
        rng = [old, "HEAD"]
    stat = subprocess.run([*git, "diff", "--stat", *rng], capture_output=True, text=True).stdout.strip()
    if not stat:
        print("openhq: already up to date")
    else:
        print("Changed in the kit:\n" + stat)
        log = subprocess.run([*git, "diff", *rng, "--", "CHANGELOG.md"], capture_output=True, text=True).stdout
        added = [ln[1:] for ln in log.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
        if added:
            print("\nCHANGELOG:\n" + "\n".join(added))
    if dry:
        print("\ndry run: nothing pulled; rerun without --dry-run to update")
        return
    rest = [x for x in argv if x != "--update"]
    os.execv(sys.executable, [sys.executable, str(kit / "installer" / "install.py"), *rest])  # the new installer


def main(argv=None):
    ap = argparse.ArgumentParser(prog="install.sh", description=__doc__.split("\n\n")[0])
    ap.add_argument("--kit", default=str(Path(__file__).resolve().parents[1]))
    ap.add_argument("--home", default=None, help="the HQ home folder (default: the installed one, else ~/openhq)")
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--update", action="store_true", help="git pull the kit (fast-forward), show the changes, reinstall")
    ap.add_argument("--purge-state", action="store_true", help="with --uninstall: delete ~/.local/state/openhq too")
    ap.add_argument("-v", "--verbose", action="store_true", help="also list unchanged files")
    raw = list(sys.argv[1:] if argv is None else argv)
    a = ap.parse_args(raw)
    if a.update:
        update(Path(a.kit), raw, a.dry_run)
        return
    inst = Installer(a)
    a.home = a.home or inst.m.get("home") or str(Path.home() / "openhq")
    if a.uninstall:
        inst.uninstall()
    else:
        inst.install()


if __name__ == "__main__":
    main()
