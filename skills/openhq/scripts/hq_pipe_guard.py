#!/usr/bin/env python3
"""PreToolUse (Bash) hook of the HQ home: HQ must read the whole result of an hq.py write command.

It denies, in HQ's own session only (the cwd is the HQ home):
- a write command piped into tail/head, sent to /dev/null, or with stderr merged into a pipe (`2>&1 |`, `|&`):
  a refusal (exit 2, "refused") piped away is never seen, and a gate it reports stays shut;
- any pipe after `ack`: its stdout is the list of task results to close;
- a backtick in the text of start, send, decision, note, followup, hold or wait, and `$(` in `start` other than
  `$(cat <file>)` / `$(< file)`: inside double quotes the shell runs them on the host before hq.py sees the text.
  The exit is `start --task-file <path>`, written with a quoted heredoc. A command that runs `hq.py batch` writes
  its ops file in the same call and its op lines carry no `hq.py`, so any live backtick or `$(` in it is denied;
- `/model` typed into a pane: `hq.py send --text "/model X"` unless X is policy.toml [models] agent (hq.py send
  checks again), and any `orca terminal send … /model …` (it bypasses hq.py's check). `/model X` rewrites the
  login's global settings.json default, so every later agent of that login that starts without --model runs on X;
- a foreground `start` at any timeout (its Orca retries and the wait for a slow agent can pass the 600 s Bash limit:
  it runs with run_in_background), and a foreground `auto-cleanup`, `resume` or `batch` with a Bash timeout under
  300 s: it can outlive the default 120 s and is then killed half-way.

The pipe deny ends with the exact fixed command (the hiding suffix deleted, nothing else changed) when one can be
built: one copy-paste. The deny stays a deny, never a rewrite (`updatedInput`), so the permission flow is unchanged;
fixed_command never changes what is denied, runs only after a deny, and returns None on any doubt.

Standalone on purpose: no hq.py import (it runs on every Bash call), never exit 2 (that would block every Bash call
on a bug); it denies through the JSON permissionDecision and fails open on anything unexpected. The WRITE table is
kept equal to hq.py's subcommands by a test (PipeGuard.test_write_table_covers_every_subcommand)."""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path


def hq_home() -> Path:
    """The HQ home, resolved like hq.py does: OPENHQ_HOME, else the installer's record, else ~/openhq."""
    home = os.environ.get("OPENHQ_HOME")
    if not home:
        cfg = Path(os.environ.get("OPENHQ_CONFIG") or "~/.config/openhq").expanduser()
        try:
            home = (cfg / "home").read_text().strip()
        except OSError:
            home = ""
    return Path(home or "~/openhq").expanduser()


WRITE = {  # cmd -> None (every op writes) or the set of write ops; read commands (snapshot, peek, task list) are free
    "pause": None, "queue": {"add", "keep", "drop", "ready", "now", "link"},
    "ack": None, "batch": None, "send": None, "start": None, "resume": None, "note": None, "mirror": None, "ping-log": None,
    "schedule-extra": None, "watch-mode": None, "auto-cleanup": None, "relays-backfill": None,
    "obligation": {"close", "link", "snooze"}, "thread": {"deliver"}, "decision": {"open", "update", "close", "supersede", "keep"},
    "task": {"close", "update"}, "followup": {"add", "close", "snooze", "link", "sweep"}, "hold": {"set", "clear"},
    "wait": {"add", "close"}, "cleanup": {"apply", "hold"}, "archive": None, "graph": {"release"}, "retro": {"answer", "done"},
}
SEGMENT_RE = re.compile(r"\s*(?:&&|\|\||;|\n)\s*")
HQ_RE = re.compile(r"(?:hq\.py|\bopenhq)\s+([\w-]+)(?:\s+([\w-]+))?")
# stderr merged into a pipe (`2>&1 |`, `|&`) can swallow a refusal whatever reads it. A plain
# `| python3 -c "json.load(sys.stdin)…"` after other writes keeps stderr (the refusal) on screen: allowed.
HIDE_RE = re.compile(r"\|\s*(?:tail|head)\b|[0-9&]?>>?\s*/dev/null|&>\s*/dev/null|>&\s*/dev/null|"
                     r"2>&1\s*\|(?!\|)|\|&")
ACK_PIPE_RE = re.compile(r"(?<!\|)\|(?!\|)")  # `ack` stdout is the results-to-close list: any pipe hides it
# Backticks in any text command; `$(` only in `start` and not `$(cat <file>)` / `$(< file)`, the file-to-text form.
# `$(git rev-parse …)` in a note is a deliberate value embedding and stays free.
TEXT_CMDS = {"start", "send", "decision", "note", "followup", "hold", "wait"}
SUBST_RE = re.compile(r"(?<!\\)`")
START_SUBST_RE = re.compile(r"\$\((?!\s*(?:cat\s|<))")
QHEREDOC_RE = re.compile(r"<<-?\s*(['\"])(\w+)\1[^\n]*\n.*?\n\s*\2\s*(?:\n|$)", re.S)
QUOTED_RE = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*\"""")
# commands that legitimately outlive the Bash tool's default 120 s: `start` waits for `worktree create` and for the
# agent to come up; `auto-cleanup` removes worktrees one by one; `resume` waits for the resumed TUI and its send
SLOW = {"start", "auto-cleanup", "resume", "batch"}  # a batch of sends runs up to ~40 s per send
SLOW_MIN_MS = 300_000
# HQ often names the script once: `Q=~/.claude/skills/openhq/scripts/hq.py; python3 $Q start …`
ALIAS_RE = re.compile(r"""(?:^|[\s;&|(])([A-Za-z_]\w*)=(["']?)([^\s;&|"']*hq\.py)\2(?=[\s;&|)]|$)""")


def expand_aliases(command: str) -> str:
    """`$Q` / `${Q}` / `"$Q"` -> `hq.py` for every variable the command sets to a path ending in hq.py."""
    for name in {m.group(1) for m in ALIAS_RE.finditer(command or "")}:
        command = re.sub(r'"?\$(?:\{%s\}|%s(?!\w))"?' % (name, name), "hq.py", command)
    return command or ""


def live_segments(command: str) -> list[str]:
    """The command split into simple commands at `&&`, `||`, `;`, `|` and newlines outside quotes, with inert text
    blanked: single-quoted strings (a ' inside double quotes is a plain character, as in "the owner's") and
    backslash escapes. A multi-line double-quoted text stays in its hq.py segment."""
    segs, cur, i, n, dq = [], [], 0, len(command), False
    while i < n:
        ch = command[i]
        if ch == "\\":
            cur.append("  ")
            i += 2
            continue
        if dq:
            dq = ch != '"'
            cur.append(ch)
        elif ch == "'":
            j = command.find("'", i + 1)
            cur.append("''")
            i = n if j < 0 else j + 1
            continue
        elif ch == '"':
            dq = True
            cur.append(ch)
        elif ch in ";|&\n":
            if cur:
                segs.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    return segs + (["".join(cur)] if cur else [])


FIX_MAX_CHARS = 1500


def fixed_command(command: str, timeout_ms=None, background: bool = False) -> str | None:
    """The command with each write segment's hiding suffix (HIDE_RE to the segment end) deleted, when the result
    passes every check of this guard; None on any doubt (ack, a heredoc, too long, nothing to cut, a cut that would
    take a closing paren or brace, an error). Positions come from a same-length mask: aliases (`$H`) → NUL runs,
    quoted text → x runs."""
    try:
        if not command or "<<" in command or len(command) > FIX_MAX_CHARS:
            return None
        mask = command
        for name in {m.group(1) for m in ALIAS_RE.finditer(command)}:
            mask = re.sub(r'"?\$(?:\{%s\}|%s(?!\w))"?' % (name, name), lambda m: "\0" * len(m.group(0)), mask)
        mask = QUOTED_RE.sub(lambda m: m.group(0)[0] + "x" * (len(m.group(0)) - 2) + m.group(0)[-1], mask)
        if len(mask) != len(command):
            return None
        cmd_re = re.compile(r"(?:hq\.py|\bopenhq|\0+)\s+([\w-]+)(?:\s+([\w-]+))?")
        bounds = [0] + [x for m in SEGMENT_RE.finditer(mask) for x in (m.start(), m.end())] + [len(mask)]
        cuts = []
        for start, end in zip(bounds[::2], bounds[1::2]):
            seg = mask[start:end]
            m = cmd_re.search(seg)
            if not m:
                continue
            cmd, op = m.group(1), m.group(2)
            if op and op.startswith("-"):
                op = None
            if cmd not in WRITE or (WRITE[cmd] is not None and op is not None and op not in WRITE[cmd]):
                continue
            if cmd == "ack" and ACK_PIPE_RE.search(seg[m.end():]):
                return None  # ack piped anywhere: the plain deny, no fixed command
            h = HIDE_RE.search(seg, m.end())
            if h:
                cut = h.start()
                while cut > m.end() and seg[cut - 1] in " \t":
                    cut -= 1
                if any(ch in mask[start + cut:end] for ch in "(){}`"):
                    return None  # the cut would take a closing paren/brace of `$(…)`, `( … )`, `{ …; }`
                cuts.append((start + cut, end))
        if not cuts:
            return None
        out = command
        for a, b in reversed(cuts):
            out = out[:a] + out[b:]
        if out == command or refusal(out) or model_refusal(out) or subst_refusal(out):
            return None
        return out
    except Exception:  # noqa: BLE001 - a fix we cannot build: the plain deny
        return None


def fix_text(command: str, timeout_ms=None, background: bool = False) -> str:
    """The suffix of the pipe deny: the fixed command (and the timeout to give it, when it is slow), or ''."""
    try:
        fixed = fixed_command(command, timeout_ms, background)
        if not fixed:
            return ""
        how = ""
        if slow_refusal(fixed, timeout_ms, background):  # `start` stays denied at any timeout: it runs in background
            how = (", with run_in_background: true" if slow_refusal(fixed, 600_000, background)
                   else ", with the Bash `timeout` parameter at 600000")
        return "\nFixed command (the hiding suffix deleted, nothing else; run exactly this" + how + "):\n" + fixed
    except Exception:  # noqa: BLE001
        return ""


def refusal(command: str) -> str | None:
    """Why this Bash command hides an hq.py write command's output, or None. Quoted text (a --text that mentions
    `| tail`) is blanked first; a heredoc body sits on its own lines, so it never joins the hq.py line."""
    command = QUOTED_RE.sub("''", expand_aliases(command or ""))
    for seg in SEGMENT_RE.split(command):
        m = HQ_RE.search(seg)
        if not m or not (HIDE_RE.search(seg[m.end():]) or (m.group(1) == "ack" and ACK_PIPE_RE.search(seg[m.end():]))):
            continue
        cmd, op = m.group(1), m.group(2)
        if op in ("--help", "-h"):
            continue
        if op and op.startswith("-"):
            op = None  # flags before the op: unknown op counts as write (conservative)
        if cmd not in WRITE or (WRITE[cmd] is not None and op is not None and op not in WRITE[cmd]):
            continue
        return (f"`hq.py {cmd}{' ' + op if op and WRITE[cmd] else ''}` is a write command: read its whole result "
                "(no `| tail`, `| head`, `>/dev/null`, `2>/dev/null`, `2>&1 |`, and no pipe at all after `ack`). "
                "A refusal (exit 2, \"refused\") must be seen and handled: piped away, the gate it reports stays "
                "shut. Run it bare; parse its output in a next call")
    return None


BATCH_SUBST_RE = re.compile(r"(?<!\\)`|\$\(")


def subst_refusal(command: str) -> str | None:
    """Why this command lets the shell run a backtick or `$(…)` inside an hq.py text argument, or None. Quoted
    heredoc bodies (<<'EOF') and single-quoted text are inert and blanked first; an unquoted <<EOF body expands.
    A command that runs `hq.py batch` writes the ops file in the same call, and its op lines carry no `hq.py`, so any
    live backtick or `$(` anywhere in it is refused (an unquoted <<EOF or `echo "…" > F`)."""
    live = live_segments(QHEREDOC_RE.sub("<<EOF_\n", expand_aliases(command or "")))
    if any((m := HQ_RE.search(seg)) and m.group(1) == "batch" for seg in live) and any(
            BATCH_SUBST_RE.search(seg) for seg in live):
        return ("`hq.py batch`: this command runs a backtick or `$(…)` while it writes the ops file (an unquoted "
                "<<EOF or a double-quoted echo), so the shell runs it before hq.py sees the text. Write the ops with "
                "a quoted heredoc (`cat > <scratch>/ops.txt <<'EOF'`) and no `$(…)` outside it")
    for seg in live:
        m = HQ_RE.search(seg)
        if m and m.group(1) in TEXT_CMDS and (SUBST_RE.search(seg[m.end():]) or (
                m.group(1) == "start" and START_SUBST_RE.search(seg[m.end():]))):
            return (f"`hq.py {m.group(1)}` text holds a backtick or `$(…)`: inside double quotes the shell runs it "
                    "on the host before hq.py sees the text, and its output lands in the brief. Write the text to a "
                    "file with a quoted heredoc (`cat > <scratch>/task.md <<'EOF'`) and pass `--task-file <path>` "
                    "(start), or single-quote the text")
    return None


def slow_refusal(command: str, timeout_ms, background: bool) -> str | None:
    """Why this foreground Bash call would kill a slow hq.py command at the tool timeout, or None."""
    if background:
        return None
    command = QUOTED_RE.sub("''", expand_aliases(command or ""))
    hits = [m.group(1) for seg in SEGMENT_RE.split(command) if (m := HQ_RE.search(seg)) and m.group(1) in SLOW]
    if not hits:
        return None
    if "start" in hits:  # Orca read retries (90 s each) and the wait for a slow agent can pass any Bash timeout
        return ("`hq.py start` can run past the 600 s Bash limit (worktree create, Orca timeouts retried after 90 s, "
                "the wait for a slow agent), and a kill leaves a half-made worktree. Re-run it with "
                "run_in_background, one start per call, and act on its output when it finishes")
    if isinstance(timeout_ms, (int, float)) and timeout_ms >= SLOW_MIN_MS:
        return None
    what = " (a batch of sends, up to ~40 s each, and a kill loses its per-op summary)" if hits[0] == "batch" else ""
    return (f"`hq.py {hits[0]}` can run past the default 120 s Bash timeout{what} and is then killed half-way. "
            "Re-run it with the Bash `timeout` parameter at 600000 (or run_in_background)")


SLASH_MODEL_RE = re.compile(r"\s*/model(?![\w-])\s*(\S*)")
OPS = {"&&", "||", ";", "|", "&", "|&"}


def agent_model() -> str | None:
    """policy.toml [models] agent of the HQ home (no built-in value), or None."""
    try:
        import tomllib
        v = (tomllib.loads((hq_home() / "policy.toml").read_text()).get("models") or {}).get("agent")
    except Exception:  # noqa: BLE001 - no file, a parse error or a non-table: no agent model
        return None
    return v.strip() if isinstance(v, str) and v.strip() else None


def model_refusal(command: str) -> str | None:
    """Why this command types `/model …` into a pane, or None. Parsed with shlex on the raw command (the quoted
    --text is the point here); a command shlex cannot split passes (fail open)."""
    if "/model" not in (command or ""):
        return None
    try:
        toks = shlex.split(expand_aliases(command))
    except ValueError:
        return None
    for i, tok in enumerate(toks):
        hq_send = tok.endswith("hq.py") and toks[i + 1:i + 2] == ["send"]
        orca_send = (tok == "orca" or tok.endswith("/orca")) and toks[i + 1:i + 3] == ["terminal", "send"]
        if not (hq_send or orca_send):
            continue
        rest = toks[i + 2:]
        rest = rest[:next((j for j, x in enumerate(rest) if x in OPS), len(rest))]
        texts = [rest[j + 1] for j, x in enumerate(rest[:-1]) if x == "--text"] + [
            x.split("=", 1)[1] for x in rest if x.startswith("--text=")]
        for text in texts:
            m = SLASH_MODEL_RE.match(text.removeprefix("$"))  # $'/model x\r': shlex keeps the $
            if not m:
                continue
            why = ("/model rewrites the login's global settings.json default, so every later agent of that login that "
                   "starts without --model runs on it")
            if orca_send:
                return (f"`orca terminal send … {text.strip()}`: refused ({why}). Use `hq.py send`: it allows only the "
                        "agent model")
            want = agent_model()
            if not want or m.group(1).strip("'\"") != want:
                return (f"`hq.py send … {text.strip()}`: refused ({why}). "
                        + (f"Only `/model {want}` (policy.toml [models] agent) may be typed"
                           if want else "With policy.toml [models] agent unset, HQ types no /model"))
    return None


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        cwd = os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or ""
        if not cwd or Path(cwd).resolve() != hq_home().resolve():
            return
        ti = payload.get("tool_input") or {}
        command = str(ti.get("command") or "")
        pipe = refusal(command)
        if pipe:  # the same deny, plus the fixed command when one can be built
            pipe += fix_text(command, ti.get("timeout"), bool(ti.get("run_in_background")))
        why = pipe or model_refusal(command) or subst_refusal(command) or slow_refusal(
            command, ti.get("timeout"), bool(ti.get("run_in_background")))
        if why:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                     "permissionDecisionReason": why}}))
    except Exception:  # noqa: BLE001 - fail open: a guard bug must never block HQ's shell
        return


if __name__ == "__main__":
    main()
    sys.exit(0)
