"""`wb status [<id>] [--json]`: 1 line for each item, or the detail of 1 item."""

from __future__ import annotations

from wb import pages, phase, state

TOKENS = ("input", "cache_read", "cache_write", "output")


def num(v) -> str:
    """The text of each number of `wb status`: an int 1,234, a float with 1 decimal 12,345.7; else str(v)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return str(v)
    return f"{v:,}" if isinstance(v, int) else f"{v:,.1f}"


def real(v) -> str:
    """A value that is a float by kind (dollars, hours, seconds, a percent) though it is stored as an int."""
    return num(float(v)) if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v)


def percent(v) -> str:
    return real(v) + "%"


def line(st: dict) -> str:
    """st["_phase"]: the phase of the item (wb/phase.py), which the caller sets; it is never saved."""
    lim = st["limits"]
    return (f"{st['id']} stage={st['stage']} status={st['status']} state={phase.slug(st['_phase']['state'])}"
            f" rounds={num(st['rounds_used'])}/{num(lim['rounds'])}"
            f" usd={real(st['usd'])}/{real(lim['usd'])} hours={real(st['seconds'] / 3600)}/{real(lim['hours'])}")


def detail(st: dict) -> list[str]:
    repo, ph = st["work"].get("repo"), st["_phase"]  # a state of before [repos] has no key
    out = [line(st) + (f" repo={repo}" if repo else "")]
    val = st.get("value")
    if isinstance(val, dict) and "points" in val and "category" in val:
        est = " (estimated)" if val.get("estimated") is True else ""
        out.append(f"  value: {val['points']} {val['category']}{est}")
    for s in st["steps"]:
        out.append(f"  step {s['n']}: {s['stage']} {s['role']} on {s['runner']}: {s['status']}"
                   f" usd={real(s['usd'])} seconds={real(s['seconds'])}"
                   f" last line: {s['last_line'] or s['reason']} (run folder: {s['run_folder']})")
    by = built_by(st["steps"])
    if by:
        out.append(f"  built by: {by}")
    out += [f"  fallback: step {s['n']} on {s['runner']}: {s['fallback']}" for s in st["steps"] if s.get("fallback")]
    q = st["question"]
    if q:
        where = f" (run folder: {q['run_folder']})" if q.get("run_folder") else ""
        out.append(f"  question: case {q['case']}: {' '.join(q['text'].split())}{where}")
    out += [f"  not verified: {x}" for x in st["not_verified"]]
    out += [f"  approval: {approval(a)}" + (" (void)" if a.get("void") else "") for a in st["approvals"]]
    if ph["who"] is not None:
        blocked = ", ".join(f"#{b['id']} ({b['state']})" for b in ph["blockers"])
        out += [f"  waits for: {ph['what']}", f"  who: {ph['who']}", f"  blocked by: {blocked or 'none'}",
                f"  since: {ph['since'] or 'none'}", f"  next: {ph['next'] or 'none'}"]
    rec = st.get("records")
    if rec:
        out.append("  records: " + records(rec))
    return out


def approval(a: dict) -> str:
    """A high approval of the spec, or an approval of a head."""
    if "spec_sha256" not in a:
        return f"{a['kind']} at {a['head']} on {a['time']}"
    kept = f", kept {len(a['kept'])} times" if a.get("kept") else ""
    return f"{a['kind']} of spec {a['spec_sha256'][:12]} ({a['spec_bytes']} bytes) on {a['time']}{kept}"


def built_by(steps) -> str | None:
    """The runner of the last READY build that did not fall back, else None."""
    return next((s.get("runner") for s in reversed(steps) if isinstance(s, dict) and s.get("role") == "builder"
                 and not s.get("fallback") and isinstance(s.get("outcome"), dict)
                 and s["outcome"].get("verdict") == "READY"), None)


def records(rec: dict) -> str:
    """1 short value for each record that the item has."""
    parts = []
    if "answers" in rec:
        parts.append(f"answers={num(len(rec['answers']))}")
    if "pr" in rec:
        parts.append(f"pr={rec['pr']['number']}")
    if "gates" in rec:
        parts.append(f"gates={num(len(rec['gates']))}")
    if "merge" in rec:
        parts.append(f"merge={rec['merge']['sha']}")
    if "follow_ups" in rec:
        parts.append(f"follow_ups={','.join(rec['follow_ups'])}")
    if "diff" in rec:
        d = rec["diff"]
        parts.append("diff=error" if "error" in d
                     else f"diff={num(d['files'])} files +{num(d['added'])} -{num(d['deleted'])}")
    return " ".join(parts)


def costs(st: dict) -> dict:
    """Dollars, tokens and seconds of the steps by stage and by role. An
    unpriced step adds no dollars; it is counted in unpriced_steps."""
    def empty():
        return {"usd": 0.0, "unpriced_steps": 0, **{k: 0 for k in TOKENS}, "seconds": 0.0}

    by_stage, by_role, total = {}, {}, empty()
    for s in st["steps"]:
        for group in (by_stage.setdefault(s["stage"], empty()), by_role.setdefault(s["role"], empty()), total):
            if isinstance(s["usd"], (int, float)):
                group["usd"] += s["usd"]
            elif s["usd"] == "unpriced":
                group["unpriced_steps"] += 1
            for k in TOKENS:
                group[k] += s["tokens"].get(k) or 0
            group["seconds"] += s["seconds"] or 0
    return {"id": st["id"], "stage": st["stage"], "status": st["status"], "item_seconds": st["seconds"],
            "by_stage": by_stage, "by_role": by_role, "total": total}


def others(cfg: dict) -> list[dict]:
    """The readable items of the state home, for the blockers of phase: a bad item folder is left out."""
    home = state.home(cfg)
    return pages.read_items(home)[0] if home.is_dir() else []


def items(cfg: dict) -> list[dict]:
    home = state.home(cfg)
    names = sorted(p.parent.name for p in home.glob("*/state.json")) if home.is_dir() else []
    return [{**state.load(cfg, n), "_folder": home / n} for n in names]  # _folder: phase reads its run.lock
