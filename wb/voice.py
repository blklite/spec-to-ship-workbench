"""waits.json of `wb pages`: the owner's waits as data for the voice page (see wb/README.md).

The same lists as the owner's work of index.html, in the same order: Needs your input, Needs merge, Queued.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from wb import events, pages

TEXT_MAX = 4000
PESTER_MAX = 1024 * 1024  # the bound of feed(): a larger pester-state.json gives no pile-up


def kind(q: dict) -> str:
    if q.get("case") == 2 and q.get("spec_questions"):
        return "spec-check"
    return "approval" if q.get("case") == 3 else "question"


def text(q: dict) -> str:
    """The text of the wait as index.html shows it: the question batch of a spec-check reply, else the question."""
    if kind(q) == "spec-check":
        reply = pages.reply_text(q.get("run_folder"))
        shown = pages.batch(reply) if reply else ""
        return shown or str(q.get("text") or "")
    return str(q.get("text") or "")


def ref(it: dict, merge: bool) -> str | None:
    """The pester ref of the wait, as wb pull-answers checks it for S, K and T: from the full question text, never
    the cut text; for a merge, the ready ref of a High tier item with no merge record, else None."""
    if merge:
        records = it.get("records") if isinstance(it.get("records"), dict) else {}
        return events.key("ready", it["id"]) if it.get("tier") == "High" and not records.get("merge") else None
    q = it.get("question")
    return events.key(q.get("case"), q.get("text")) if isinstance(q, dict) else None


def wait(it: dict, held: list[dict], merge: bool = False, queued: bool = False) -> dict:
    q = it.get("question") if not merge and isinstance(it.get("question"), dict) else {}
    opts = pages.options(q)
    end = pages.last_end(it)
    return {"id": it["id"], "kind": "merge" if merge else kind(q), "case": q.get("case"),
            "text": text(q)[:TEXT_MAX], "options": opts, "qhash": pages.qhash(q, opts) if opts else None,
            "ref": ref(it, merge),
            "since": end and end.isoformat(), "queued": queued,
            "blocks": [h["id"] for h in held if pages._queued(h).get("after") == str(it["id"])]}


def _finite(s: str) -> float:
    v = float(s)
    if not math.isfinite(v):  # 1e999: JSON.parse of the page would not read the Infinity that json.dumps writes
        raise ValueError(s)
    return v


def _nonfinite(s: str):
    raise ValueError(s)  # NaN, Infinity and -Infinity are no JSON


def pileup(home: Path):
    """The pileup block of pester-state.json, else None: also for a file above PESTER_MAX bytes, nested too deep or
    with a number that is not finite."""
    path = home / pages.PESTER
    try:
        if not path.is_file():  # never open a FIFO: the build would hang
            return None
        with path.open("rb") as f:
            raw = f.read(PESTER_MAX + 1)
        ps = json.loads(raw, parse_float=_finite, parse_constant=_nonfinite) if len(raw) <= PESTER_MAX else None
    except (OSError, ValueError, RecursionError):  # RecursionError: JSON nested too deep
        return None
    pile = ps.get("pileup") if isinstance(ps, dict) else None
    return pile if isinstance(pile, dict) else None


def waits_json(items: list[dict], fd: dict | None, home: Path, built: str) -> str:
    now, merges, later, _ = pages.lists(items, fd)
    merges = merges if fd else []  # no feed: merges are not known
    waits = ([wait(it, later) for it in now] + [wait(it, later, merge=True) for it in merges]
             + [wait(it, later, queued=True) for it in later])
    data = {"built": built, "merges_known": fd is not None, "waits": waits, "pileup": pileup(home)}
    # the same values as JSON, with no raw < > or & that a browser could read as a tag
    return json.dumps(data, indent=1).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026") + "\n"
