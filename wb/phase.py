"""The derived state of an item, for display only (see wb/README.md): status, stage and state.json stay as they are.

phase(cfg, st, items) applies the rules below, first match wins (L: a live pid from run.holder):

 1. closed and an open live step: deploy blocked            6. other waiting (a hold too): waiting, with its case
 2. closed: merged                                          7. running and L: running
 3. ready: gate pending with no gates, else merge pending   8. running, a Build after item not closed: build blocked
 4. waiting with spec_questions: spec blocked               9. running, stage build or rework: ready to build
 5. waiting, case 3: build blocked                         10. other running: queued

Closed: records.merge, or records.by_hand of `wb record by-hand` (an item closed by hand is closed as a merged item).
Each state but running and merged has its details: what, who, blockers, since and next. A state with a status
that is none of the 3 is the status, with no details: a hand-edited state never raises here.
"""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

from wb import events, pages, run, state

STATES = ("queued", "ready to build", "running", "build blocked", "spec blocked", "waiting", "gate pending",
          "merge pending", "deploy blocked", "merged")
# 1 line for each state, for the state page
MEANS = {"queued": "the next step can start; no process runs it",
         "ready to build": "the next step of the build or the rework can start; no process runs it",
         "running": "a live process runs a step",
         "build blocked": "a High tier item waits for the approval, or an item named on Build after is not merged",
         "spec blocked": "the spec check has questions: the spec needs an amend",
         "waiting": "the item waits for an answer",
         "gate pending": "ready, with no gate recorded",
         "merge pending": "ready, with a gate recorded and no merge",
         "deploy blocked": "merged, with a live step still open",
         "merged": "merged, with no open live step"}
WHAT_MAX = 120


def slug(name: str) -> str:
    """The form of a state in a file name and in the status line: a space is a -."""
    return name.replace(" ", "-")


def after(path) -> list[str]:
    """The ids that the spec at path names on its "Build after:" line, in the first sentence after it; an OSError,
    a TypeError or a ValueError when there is no readable spec."""
    m = re.search(r"Build after:\**(.*)", Path(path).read_text(encoding="utf-8"))
    return re.findall(r"#([A-Za-z0-9][A-Za-z0-9_-]*)", re.split(r"\.(?:\s|$)", m.group(1))[0] if m else "")


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _folder(cfg: dict, st: dict) -> Path:
    return st["_folder"] if isinstance(st.get("_folder"), Path) else state.item_dir(cfg, st["id"])


def _named(st: dict) -> list[str]:
    try:
        return after(_dict(st.get("spec")).get("path"))
    except (OSError, TypeError, ValueError):  # no spec
        return []


def _line(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= WHAT_MAX else text[:WHAT_MAX - 3] + "..."


def closed(rec: dict) -> bool:
    """A merge record, or the close of `wb record by-hand`: the item is closed as a merged item."""
    return bool(rec.get("merge") or rec.get("by_hand"))


def _since(cfg: dict, st: dict, folder: Path, rec: dict) -> str | None:
    """The end of the last step, else the time of the last wait line of the item, else the merge time, else the
    time of the close by hand."""
    found = pages.counters({**st, "_folder": folder}) if "_counters" not in st else st["_counters"]
    end = found[-1].get("end") if found else None
    if isinstance(end, str):
        return end
    try:  # shortcut: reads the whole log for an item with no step end; upgrade if the log grows large
        lines = (state.home(cfg) / events.FILE).read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        lines = []
    for raw in reversed(lines):
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("kind") == "wait" and ev.get("item") == st.get("id") \
                and isinstance(ev.get("time"), str):
            return ev["time"]
    for key in ("merge", "by_hand"):
        t = _dict(rec.get(key)).get("time")
        if isinstance(t, str):
            return t
    return None


def phase(cfg: dict, st: dict, items: list[dict], deep: bool = True) -> dict:
    """{state, what, who, blockers [{id, state}], since, next}; the details are None for running, merged and a
    status that is none of the 3. items: the other items, for Build after and a hold; deep False gives the
    blockers no state (1 level: 2 items that name each other end)."""
    id_, status = str(st.get("id")), st.get("status")
    rec, q = _dict(st.get("records")), _dict(st.get("question"))
    by_id = {str(it.get("id")): it for it in items}
    owner = str(_dict(cfg.get("owner")).get("name") or "the owner")
    live = [x for x in rec.get("live") if isinstance(x, dict)] if isinstance(rec.get("live"), list) else []
    open_ = [x for x in live if x.get("done") is None]  # as cli._open_step
    blockers, nxt = [], None
    folder, WB = _folder(cfg, st), pages.WB_COMMAND
    case = q.get("case")
    wait = _line(f"case {case}: {q.get('text') or ''}")
    if closed(rec) and open_:
        name, who, what = "deploy blocked", "main session", _line(f"live step open: {open_[0].get('text')}")
        # --done=<text>: argparse takes a text that starts with "-" only in the joined form
        nxt = f"{WB} record {id_} live --done={shlex.quote(str(open_[0].get('text')))}"
    elif closed(rec):
        return {"state": "merged", **dict.fromkeys(("what", "who", "blockers", "since", "next"))}
    elif status == "ready" and not (isinstance(rec.get("gates"), list) and rec["gates"]):
        name, who, what = "gate pending", "main session", "ready: no gate is recorded"
    elif status == "ready":
        name, who, what = "merge pending", owner if st.get("tier") == "High" else "main session", \
            "ready: the gate is recorded, the merge is not"
    elif status == "waiting" and q.get("spec_questions"):
        name, who, what = "spec blocked", owner, wait
        nxt = f"amend the spec, then {WB} intake <spec> --id {id_}"
    elif status == "waiting" and case == 3:
        name, who, what, nxt = "build blocked", owner, wait, f"{WB} approve {id_} high"
    elif status == "waiting":
        name, who, what, nxt = "waiting", owner, wait, f"{WB} answer {id_} --file <file>"
        if q.get("budget"):  # wb answer refuses a budget stop (machine.refusal)
            nxt = f"raise the limits in the spec, then {WB} intake <spec> --id {id_}"
        held = _dict(q.get("queued")).get("after")
        blockers = [held] if isinstance(held, str) else []
    elif status != "running":
        return {"state": str(status), **dict.fromkeys(("what", "who", "blockers", "since", "next"))}
    elif run.holder(folder / "run.lock") is not None:
        return {"state": "running", **dict.fromkeys(("what", "who", "blockers", "since", "next"))}
    else:
        blockers = _named(st)
        open_after = [b for b in blockers if b in by_id and not closed(_dict(by_id[b].get("records")))]
        if open_after:
            name, who = "build blocked", " ".join(f"#{b}" for b in open_after)
            what = _line("Build after: " + ", ".join(f"#{b}" for b in open_after) + " not merged")
        elif st.get("stage") in ("build", "rework"):
            name, who, nxt = "ready to build", "main session", f"{WB} run-next {id_}"
            what = f"stage {st.get('stage')}: the next step can start"
        else:
            name, who, what = "queued", "main session", f"stage {st.get('stage')}: the next step can start"
    return {"state": name, "what": what, "who": who,
            "blockers": [{"id": b, "state": (phase(cfg, by_id[b], items, False)["state"] if deep else None)
                          if b in by_id else "unknown"} for b in blockers],
            "since": _since(cfg, st, folder, rec), "next": nxt}
