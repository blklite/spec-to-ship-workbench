"""The card Summary at the top of results.html and its list pages summary-<window>.html (see wb/README.md, pages).

Facts of the state home only, for the last full day, 7 days and 30 days up to the last local midnight, plus all-time
Value through that midnight. Counts link to the list pages, which show the items behind each line. No title or text
of an item or an event shows.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import statistics
from collections import Counter
from pathlib import Path

from wb import events, pages

WINDOWS = (("day", "Last day", 1), ("week", "Last week", 7), ("month", "Last month", 30))
KINDS = (("merged", "Merged"), ("stopped", "Stopped or closed"), ("gates", "Gates"),
         ("rework", "Rework and escaped defects"), ("spend", "Spend"), ("waits", "Owner waits"))
TIERS = ("Low", "Medium", "High", "no data")
DEFAULT_REPO = "workbench"  # the label of a default or missing work.repo


def read_events(home: Path) -> list[dict]:
    """The event objects with a string kind and item and a readable time (as _t); [] with no readable file."""
    try:
        lines = (home / events.FILE).read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):  # ValueError: not UTF-8
        return []
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (isinstance(e, dict) and isinstance(e.get("kind"), str) and isinstance(e.get("item"), str)
                and (t := pages._time(e.get("time")))):
            out.append({**e, "_t": t})
    return out


def _num(v) -> float | None:
    """A finite number as a float, else None."""
    try:
        f = float(pages._number(v))
    except (TypeError, OverflowError):  # TypeError: not a number; OverflowError: an int above the float range
        return None
    return f if math.isfinite(f) else None


def _list(v) -> list[dict]:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def gates(items: list[dict], evs: list[dict]) -> list[tuple]:
    """Each gate as (item id, time, failed first). Before the first gate event of the home: each records.gates entry
    and each gate_failed event, failed first when the first gate of its (item, head) failed. From it on: each gate
    event, failed first at attempt 1 with a result other than pass."""
    cut = min((e["_t"] for e in evs if e["kind"] == "gate"), default=None)
    old = [(str(it["id"]), g.get("head"), t, (_num(pages._dict(g.get("host")).get("failed")) or 0) > 0)
           for it in items for g in _list(pages._dict(it.get("records")).get("gates"))
           if (t := pages._time(g.get("time")))]
    old += [(e["item"], e.get("head"), e["_t"], True) for e in evs if e["kind"] == "gate_failed"]
    seen, out = set(), []
    for id_, head, t, failed in sorted((g for g in old if cut is None or g[2] < cut), key=lambda g: g[2]):
        key = (id_, head if isinstance(head, str) else None)  # a null head is 1 more head value
        out.append((id_, t, failed and key not in seen))
        seen.add(key)
    return out + [(e["item"], e["_t"], pages._number(e.get("attempt")) == 1 and isinstance(e.get("result"), str)
                   and e["result"] != "pass") for e in evs if e["kind"] == "gate"]


def window(items: list[dict], merged: list[dict], evs: list[dict], gate_list: list[tuple], start, end, name: str):
    """(the lines of 1 window as markup, {line kind: the ids of the items behind it})."""
    def inside(t) -> bool:
        return t is not None and start <= t < end

    def a(n, kind: str) -> str:
        return f'<a href="summary-{name}.html#{kind}">{n}</a>'

    lines, ids = [], {}
    if merged:
        repos = Counter(r if isinstance(r := pages._dict(it.get("work")).get("repo"), str) and r and r != "default"
                        else DEFAULT_REPO for it in merged)
        tiers = Counter(t if (t := pages._tier(it)) in TIERS else "no data" for it in merged)
        rs = ", ".join(f"{pages.esc(r)} {a(n, 'merged')}"
                       for r, n in sorted(repos.items(), key=lambda x: (-x[1], x[0])))
        ts = ", ".join(f"{t} {a(tiers[t], 'merged')}" for t in TIERS if tiers[t])
        lines.append(f"Merged {a(len(merged), 'merged')}: {rs}. Tier: {ts}.")
        ids["merged"] = {str(it["id"]) for it in merged}
    stopped = {e["item"] for e in evs if e["kind"] in ("stop", "closed_by_hand") and inside(e["_t"])}
    if stopped:
        lines.append(f"Stopped or closed {a(len(stopped), 'stopped')}.")
        ids["stopped"] = stopped
    gs = [g for g in gate_list if inside(g[1])]
    if gs:
        failed = sum(g[2] for g in gs)
        lines.append(f"Gates {a(len(gs), 'gates')}" + (f", {a(failed, 'gates')} failed first" if failed else "") + ".")
        ids["gates"] = {g[0] for g in gs}
    steps = [(str(it["id"]), role, c) for it in items for role, c in zip(pages.roles(it), it["_counters"])
             if inside(pages._time(c.get("end")))]
    rework = [id_ for id_, role, _ in steps if role == "rework"]
    defects = [str(it["id"]) for it in items for d in _list(pages._dict(it.get("records")).get("defects"))
               if inside(pages._time(d.get("time")))]
    parts = ", ".join(f"{part} {a(n, 'rework')}" for part, n in (("rework rounds", len(rework)),
                                                                  ("escaped defects", len(defects))) if n)
    if parts:
        lines.append(parts[0].upper() + parts[1:] + ".")
        ids["rework"] = {*rework, *defects}
    usd = sum(_num(c.get("usd")) or 0 for *_, c in steps)
    hours = sum(_num(c.get("seconds")) or 0 for *_, c in steps) / 3600
    if usd or hours:
        lines.append(f"Spend {a(f'${usd:.2f}', 'spend')}, {hours:.1f} build hours.")
        ids["spend"] = {id_ for id_, *_ in steps}
    ws = [e for e in evs if inside(e["_t"]) and (e["kind"] == "answer" and e.get("by") != "main"
                                                 or e["kind"] == "wait_end" and e.get("how") != "answer")]
    if ws:
        mins = [m for e in ws if (m := _num(e.get("minutes"))) is not None]
        median = f", median {math.floor(statistics.median(mins) + 0.5)} min" if mins else ""  # half up
        lines.append(f"Owner waits {a(len(ws), 'waits')}{median}.")
        ids["waits"] = {e["item"] for e in ws}
    return lines, ids


def value_rows(merged: list[dict]) -> list[tuple]:
    rows = []
    for it in merged:
        value = pages._dict(it.get("value"))
        points = value.get("points")
        if type(points) is int:
            rows.append((it["_id"], points, "estimated" if value.get("estimated") is True else "spec"))
        else:
            rows.append((it["_id"], "none", "none"))
    return rows


def value_line(rows: list[tuple], name: str) -> str:
    def count(text) -> str:
        return f'<a href="summary-{name}.html#value">{text}</a>'

    spec = [points for _, points, source in rows if source == "spec"]
    estimated = [points for _, points, source in rows if source == "estimated"]
    valued = len(spec) + len(estimated)
    missing = len(rows) - valued
    none = f"no Value: {count(missing)}" if missing else ""
    all_time = name == "all"
    if not all_time and not valued:
        return f"Value delivered: {none}."

    label, n, noun = ("All time: Value", len(rows), "merged item") if all_time else (
        "Value delivered:", valued, "item")
    parts = []
    if spec:
        parts.append(f"spec {sum(spec)}")
    if estimated:
        across = "" if all_time else f" across {count(len(estimated))}"
        parts.append(f"estimated {sum(estimated)}{across}")
    split = f" ({', '.join(parts)})" if parts else ""
    noun_text = f"{n} {noun}{'s' if n != 1 else ''}"
    return (f"{label} {sum(spec) + sum(estimated)} across {count(noun_text)}{split}"
            f"{', ' + none if none else ''}.")


def value_table(rows: list[tuple]) -> str:
    return '<h2 id="value">Value delivered</h2>\n' + pages.table(("Item", "Points", "Source"), rows)


def summary(home: Path, items: list[dict], now: dt.datetime, built: str, key: str | None) -> tuple[str, dict]:
    """(the card Summary, {file name: page} of each window with a line and of All time with a merge). now: local."""
    end = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(dt.timezone.utc)
    last = now.date() - dt.timedelta(days=1)
    evs = read_events(home)
    gate_list = gates(items, evs)
    body, out = f"<p>Through {pages.MONTHS[last.month - 1]} {last.day}.</p>\n", {}
    merged = [(it, t) for it in items
              if (t := pages._time(pages._dict(pages._dict(it.get("records")).get("merge")).get("time")))
              and t < end]
    for name, title, days in WINDOWS:
        start = end - dt.timedelta(days=days)
        window_merged = [it for it, t in merged if start <= t]
        lines, ids = window(items, window_merged, evs, gate_list, start, end, name)
        rows = value_rows(window_merged)
        if rows:
            lines.append(value_line(rows, name))
        body += f"<h3>{title}</h3>\n" + "".join(f"<p>{ln}</p>\n" for ln in lines or ["No activity."])
        if lines:
            out[f"summary-{name}.html"] = pages.page(f"Summary: {title}", built, "".join(
                f'<h2 id="{k}">{h}</h2>\n' + pages.table(pages.ROW_HEAD, [pages.row(it) for it in items
                                                                         if str(it["id"]) in ids[k]])
                for k, h in KINDS if k in ids) + (value_table(rows) if rows else ""), key)
    rows = value_rows([it for it, _ in merged])
    body += "<h3>All time</h3>\n"
    if rows:
        body += f"<p>{value_line(rows, 'all')}</p>\n"
        out["summary-all.html"] = pages.page("Summary: All time", built, value_table(rows), key)
    else:
        body += "<p>No activity.</p>\n"
    return pages.card("Summary", body), out
