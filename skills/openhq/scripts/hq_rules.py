"""Rule packs: which rules reach the HQ session and which reach a worker of one project (references/rules.md).

Inputs: the kit's catalogue (../rules.toml), the switches in policy.toml and the owner's own rules (rules.own.toml in
the HQ home). Pure functions: no state, no subprocess, no clock.

Order, the first that speaks wins: a locked rule is always on · the project's rules_off / rules_on · `[rules] off`
(the whole HQ) · the project's own packs or kind · `[rules] on` · `[rules] packs_off`. No key at all = every pack on.
"""
from __future__ import annotations

import functools
import re
import tomllib
from pathlib import Path

CATALOGUE = Path(__file__).resolve().parent.parent / "rules.toml"
OWN_NAME = "rules.own.toml"
OWN_PACK = "own"
AUDIENCES = ("hq", "worker", "both")
SHAPES = ("ship", "scout", "review")
OWN_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
HQ_LISTS = ("packs_off", "off", "on")              # [rules]
PROJECT_LISTS = ("packs", "rules_off", "rules_on")  # [default] and [repo.<name>]
# 0.5.0 kept the rules as one flat list in the HQ home's CLAUDE.md. Your edited copy is yours, so it stays there.
OLD_LIST_RE = re.compile(r"^## Operating rules\s*$", re.M)


@functools.lru_cache(maxsize=1)
def catalogue() -> dict:
    d = tomllib.loads(CATALOGUE.read_text(encoding="utf-8"))
    return {"packs": d["packs"], "kinds": d["kinds"], "rules": tuple(d["rule"])}


def packs() -> tuple[str, ...]:
    return tuple(catalogue()["packs"])


def kinds() -> dict[str, list[str]]:
    return catalogue()["kinds"]


def _strings(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _list(v) -> list[str]:
    """A list of strings, else nothing: a policy that skipped `problems` (an old last-good copy) must not stop HQ."""
    return v if _strings(v) else []


def _table(v) -> dict:
    return v if isinstance(v, dict) else {}


def problems(policy: dict) -> list[str]:
    """Errors in the switches of a parsed policy: a wrong type, an unknown pack or kind. An unknown or locked rule id is
    no error (a later release may retire a rule): `resolve` says so in its notices."""
    errs = []
    rules = policy.get("rules")
    known = ", ".join(packs())
    if isinstance(rules, dict):
        for k in HQ_LISTS:
            if k in rules and not _strings(rules[k]):
                errs.append(f"[rules] {k} must be a list of strings")
        if _strings(rules.get("packs_off")) and (bad := [x for x in rules["packs_off"] if x not in packs()]):
            errs.append(f"[rules] packs_off: unknown {', '.join(bad)}; the packs are {known}")
    repos = policy.get("repo")
    tables = [("default", policy.get("default"))]
    tables += [(f"repo.{n}", t) for n, t in repos.items()] if isinstance(repos, dict) else []
    for where, t in tables:
        if not isinstance(t, dict):
            continue
        for k in PROJECT_LISTS:
            if k in t and not _strings(t[k]):
                errs.append(f"[{where}] {k} must be a list of strings")
        if _strings(t.get("packs")) and (bad := [x for x in t["packs"] if x not in packs()]):
            errs.append(f"[{where}] packs: unknown {', '.join(bad)}; the packs are {known}")
        if "kind" in t and not (isinstance(t["kind"], str) and t["kind"] in kinds()):
            errs.append(f"[{where}] kind = {t['kind']!r}: use one of {', '.join(kinds())}")
    return errs


def own_rules(home: Path) -> tuple[list[dict], list[str]]:
    """(the owner's rules, notices). An entry that cannot be used is named and skipped; the others still count."""
    f = Path(home) / OWN_NAME
    try:
        rows = tomllib.loads(f.read_text(encoding="utf-8")).get("rule", [])
    except FileNotFoundError:
        return [], []
    except (OSError, ValueError) as e:
        return [], [f"{OWN_NAME} cannot be read ({e}): none of your own rules is in force until it is fixed"]
    out, notes, seen = [], [], set()
    for i, r in enumerate(rows if isinstance(rows, list) else [], 1):
        rid = r.get("id") if isinstance(r, dict) else None
        why = None
        if not isinstance(rid, str) or not OWN_ID_RE.fullmatch(rid):
            why = "needs an id of small letters, digits and dashes"
        elif rid in seen:
            why = "has an id that another rule of yours uses"
        elif not isinstance(r.get("text"), str) or not r["text"].strip():
            why = "needs a text"
        elif r.get("pack", OWN_PACK) not in (OWN_PACK, *packs()):
            why = f"names an unknown pack {r['pack']!r}"
        elif r.get("for", "both") not in AUDIENCES:
            why = "for must be hq, worker or both"
        elif "projects" in r and not _strings(r["projects"]):
            why = "projects must be a list of names"
        if why:
            notes.append(f"{OWN_NAME}: rule {rid or i} {why}: left out")
            continue
        seen.add(rid)
        out.append({"id": f"{OWN_PACK}.{rid}", "pack": r.get("pack", OWN_PACK), "text": " ".join(r["text"].split()),
                    "why": " ".join(str(r.get("why") or "").split()), "for": r.get("for", "both"), "own": True,
                    **({"projects": r["projects"]} if "projects" in r else {})})
    return out, notes


def _pack_choice(policy: dict, project: str | None) -> tuple[list[str] | None, str]:
    """(the packs the project chose, the key that says so), or (None, "") without a choice of its own."""
    if project is None:
        return None, ""
    repo = _table(_table(policy.get("repo")).get(project))
    for where, t in ((f"[repo.{project}]", repo), ("[default]", _table(policy.get("default")))):
        if _strings(t.get("packs")):
            return list(t["packs"]), f"{where} packs"
        if isinstance(t.get("kind"), str):
            return list(kinds().get(t["kind"], packs())), f"{where} kind = {t['kind']}"
    return None, ""


def resolve(policy: dict, home: Path, project: str | None = None) -> dict:
    """The rules of one project (None = the HQ session): {"project", "choice", "packs", "rules", "notices"}. Every rule
    of the catalogue and of the owner is in `rules` with `on` (bool) and `source` (what decided it)."""
    conf = _table(policy.get("rules"))
    default = _table(policy.get("default"))
    repo = _table(_table(policy.get("repo")).get(project)) if project is not None else {}
    hq_off, hq_on, packs_off = (set(_list(conf.get(k))) for k in ("off", "on", "packs_off"))
    p_off, p_on = {}, {}  # rule id -> the key that says so; the project's own table beats [default]
    if project is not None:
        for where, t in (("[default]", default), (f"[repo.{project}]", repo)):
            for rid in _list(t.get("rules_off")):
                p_off[rid] = f"{where} rules_off"
                p_on.pop(rid, None)
            for rid in _list(t.get("rules_on")):
                p_on[rid] = f"{where} rules_on"
                p_off.pop(rid, None)
    chosen, choice = _pack_choice(policy, project)
    by_kind = " kind = " in choice
    active = [p for p in packs() if (p in chosen if chosen is not None else True)
              and not (p in packs_off and (chosen is None or by_kind))]
    own, notices = own_rules(home)
    rows = []
    for r in (*catalogue()["rules"], *own):
        rid, pack = r["id"], r["pack"]
        if r.get("projects") is not None and project not in r["projects"]:
            continue  # the owner wrote it for other projects
        origin = OWN_NAME if r.get("own") else "kit"
        in_pack = pack == OWN_PACK or pack in active
        if r.get("locked"):
            on, source = True, "locked"
        elif rid in p_off:
            on, source = False, p_off[rid]
        elif rid in p_on:
            on, source = True, p_on[rid]
        elif rid in hq_off:
            on, source = False, "[rules] off"
        elif in_pack:
            on, source = True, (origin if pack == OWN_PACK else choice or "pack on by default")
        elif chosen is None and rid in hq_on:
            on, source = True, "[rules] on"
        else:
            on, source = False, "[rules] packs_off" if pack in packs_off and (chosen is None or by_kind) \
                else f"pack not in {choice}"
        rows.append({**r, "for": r.get("for", "both"), "on": on, "source": source, "origin": origin})
    ids = {r["id"] for r in (*catalogue()["rules"], *own)}
    locked = {r["id"] for r in catalogue()["rules"] if r.get("locked")}
    asked_off = {**{x: "[rules] off" for x in hq_off}, **p_off}
    for rid, where in sorted(asked_off.items()):
        if rid in locked:
            notices.append(f"{where}: {rid} is a safety rule and stays on")
    for rid, where in sorted({**asked_off, **{x: "[rules] on" for x in hq_on}, **p_on}.items()):
        if rid not in ids:
            notices.append(f"{where}: no rule has the id {rid}")
    if "core" not in active:
        notices.append(f"{choice if chosen is not None and 'core' not in chosen else '[rules] packs_off'}: the core pack is "
                       f"off, but its safety rules stay on: {', '.join(sorted(locked))}")
    return {"project": project, "choice": choice, "packs": active, "rules": rows, "notices": notices}


def all_notices(policy: dict, home: Path) -> list[str]:
    """The notices of the HQ session and of every project in policy.toml, each once."""
    out = resolve(policy, home)["notices"]
    for name in _table(policy.get("repo")):
        out += [n for n in resolve(policy, home, name)["notices"] if n not in out]
    return out


def on(eff: dict, rule_id: str) -> bool:
    return any(r["id"] == rule_id and r["on"] for r in eff["rules"])


def pack_on(eff: dict, pack: str) -> bool:
    return pack in eff["packs"]


def for_reader(eff: dict, reader: str, shape: str | None = None) -> list[dict]:
    """The rules in force that `reader` ("hq" or "worker") gets, for a worker only those its task shape can use. The
    owner's own come first."""
    rows = [r for r in eff["rules"] if r["on"] and r["for"] in (reader, "both")
            and (reader == "hq" or shape is None or shape in r.get("shapes", SHAPES))]
    return sorted(rows, key=lambda r: not r.get("own"))


def lines(rows: list[dict]) -> list[str]:
    """One line per rule under its pack; the reason stays in `hq.py rules --project`."""
    out, pack = [], None
    for r in rows:
        if (head := "your own rules" if r.get("own") else r["pack"]) != pack:
            pack = head
            out.append(f"## {pack}")
        out.append(f"- {r['text']}")
    return out


def own_choices(policy: dict) -> list[str]:
    """One line per project whose rules differ from the HQ session's."""
    out = []
    for name, t in _table(policy.get("repo")).items():
        if not isinstance(t, dict):
            continue
        said = [f"kind = {t['kind']}"] if isinstance(t.get("kind"), str) else []
        said += [f"{k} = {', '.join(t[k]) or 'none'}" for k in PROJECT_LISTS if _strings(t.get(k))]
        if said:
            out.append(f"- {name}: {'; '.join(said)}")
    return out


def old_list(home: Path) -> bool:
    """The HQ home's CLAUDE.md still holds the flat list of 0.5.0, which no switch reaches."""
    try:
        return bool(OLD_LIST_RE.search((Path(home) / "CLAUDE.md").read_text(encoding="utf-8")))
    except OSError:
        return False
