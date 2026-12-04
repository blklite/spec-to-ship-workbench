"""`wb pester`: push the owner while an item waits, more until the owner acts (see wb/README.md).

A cron job runs it every 5 minutes with [pester] enabled = true. It holds pester.flock of the state home (a held lock:
BUSY), reads the whole lines after the offset in pester-state.json (the first run starts at the end of events.jsonl,
and from there wb notify leaves the waits to pester; a run while pester is off reads the lines and pushes nothing, so
the first run on starts where it stopped), and opens 1 wait for each wait line and each High tier ready line: its ref
is the key of the line, or events.key("ready", id). A wait ends when state.json no longer shows it
(notify.still_open), checked at each run, except at the run that reads a wait line of the last 10 minutes, or up to 1
minute after the run's time, by its own time (the stage machine saves after the line); a line with no usable time is
checked. A new wait goes at once, unless acked; a repeat goes 30 minutes after the first push of the wait, then each
60 minutes, and never within 30 minutes of the last push. 1 push lists every due wait, oldest first, at the highest
level of them: the first push of a wait is default, the second high, each later 1 max. In pester.quiet, in
pages.time_zone, a new wait still goes and a due repeat is held (counted in held) until the first run after their end.
A snooze line of the wait (S on waits.html, through wb pull-answers) holds its repeats for 60 minutes; an ack line (K)
ends them until a new wait. A pile-up, 3 open waits or 1 open 24 hours out of the quiet hours (an acked wait is not
open), gets 1 max push that lists each open wait, oldest first, with the open items that name it on the "Build after:"
line of their spec, at most each 4 hours, also across 2 pile-ups (pile_last holds the time of the last), and 1 default
push when it ends; both wait for the end of the quiet hours. pester-state.json holds it in pileup: {"since", "last",
"refs"}, or null. A failed send saves nothing; each push sent before it in the run is saved.

pester-log.jsonl gets 1 line for each push, {"id", "time", "type": wait, pileup or cleared, "refs", "priority"}, and 1
for the first response to it, {"push", "time", "how": ended, snooze, ack or talk, "minutes"}: the minutes from the
push to the response out of the quiet hours. A wait that ends has the time of the first run that sees it.
pester-state.json keeps the lines in pending until their append: a failed write of the log loses none. It saves with
them pending_at, the size of the log before the append; a run that finds the log from that size to be exactly those
lines drops them, so a failed state write after the append adds none twice.
"""

from __future__ import annotations

import datetime as dt
import json
import re

from runner import UsageError
from wb import events, notify, pages, phase, state

STATE = "pester-state.json"
LOG = "pester-log.jsonl"
GAP = dt.timedelta(minutes=30)  # from the last push to a repeat, and from the first push to the second
HOURLY = dt.timedelta(minutes=60)
SNOOZE = dt.timedelta(minutes=60)
PILE_WAITS = 3  # open waits that make a pile-up
PILE_AGE = dt.timedelta(hours=24)  # or 1 wait this long out of the quiet hours
PILE_EVERY = dt.timedelta(hours=4)
LATE = dt.timedelta(days=30)  # the oldest time of a line that pester takes; older: the time of the run
RACE = dt.timedelta(minutes=10)  # a wait line this recent goes before state.json shows it; older: still_open first
SKEW = dt.timedelta(minutes=1)  # a line is stamped in whole seconds, after the clock of the run was taken
LEVELS = ("default", "high", "max")


def settings(cfg: dict) -> dict:
    """The [pester] table, checked, and the zone; a bad value is a usage error."""
    conf = cfg.get("pester")
    conf = conf if isinstance(conf, dict) else {}
    if not isinstance(conf.get("enabled"), bool):
        raise UsageError("pester.enabled must be true or false")
    if not (isinstance(conf.get("quiet"), str) and re.fullmatch(f"{notify.HM}-{notify.HM}", conf["quiet"])):
        raise UsageError('pester.quiet must be "HH:MM-HH:MM"')
    return {**conf, "zone": pages.zone(cfg)}


def clock() -> dt.datetime:
    """The time of a run with no clock given, as the command line makes it; the tests replace it."""
    return dt.datetime.now(dt.timezone.utc)


def run(cfg: dict, now: dt.datetime | None = None) -> tuple[int, int] | None:
    """(sent, held) of 1 run, or None when pester is off; notify.Busy when another run holds pester.flock,
    notify.Failed when a push or the state home fails. A run while off moves the cursor of a state that exists."""
    conf = settings(cfg)
    if not conf["enabled"]:
        if (state.home(cfg) / STATE).exists():  # else the first run on starts at the end
            notify.locked(cfg, "pester.flock", lambda: _run(cfg, conf, None, now or clock()))
        return None
    nconf = notify.settings(cfg)
    return notify.locked(cfg, "pester.flock", lambda: _run(cfg, conf, nconf, now or clock()))


def quiet_minutes(conf: dict, start: dt.datetime, end: dt.datetime) -> float:
    """The minutes from start to end that fall in the quiet hours pester.quiet of conf, in its zone."""
    qs, qe = (notify._hm(t) for t in conf["quiet"].split("-"))
    total, day = 0.0, start.astimezone(conf["zone"]).date() - dt.timedelta(days=1)
    while day <= end.astimezone(conf["zone"]).date():
        # in UTC: a subtraction of 2 times of 1 ZoneInfo ignores a change of the offset
        a = dt.datetime.combine(day, qs, conf["zone"]).astimezone(dt.timezone.utc)
        b = dt.datetime.combine(day + dt.timedelta(days=qe < qs), qe, conf["zone"]).astimezone(dt.timezone.utc)
        total += max((min(b, end) - max(a, start)).total_seconds() / 60, 0.0)
        day += dt.timedelta(days=1)
    return total


def blocks(cfg: dict) -> dict[str, list[str]]:
    """For each item id, the open items (no merge record) whose spec names it on its "Build after:" line, in the
    first sentence after it."""
    out = {}
    for it in pages.read_items(state.home(cfg))[0]:
        try:
            refs = [] if it["records"].get("merge") else phase.after(it["spec"]["path"])
        except (OSError, TypeError, ValueError, AttributeError, KeyError):  # no spec, or a hand-edited state
            continue
        for ref in refs:
            out.setdefault(ref, []).append(it["id"])
    return out


def age(start: str, now: dt.datetime) -> str:
    minutes = int((now - dt.datetime.fromisoformat(start)).total_seconds() // 60)
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60} min"


def line(w: dict, now: dt.datetime) -> str:
    what = f"case {w['case']}" if w["kind"] == "wait" else "In Review"
    return f"#{w['item']} {what}, {age(w['start'], now)}"


def _read(ps: dict, ev: dict, now: dt.datetime, respond) -> str | None:
    """The wait of a wait line or a High tier ready line, or the snooze, ack or talk of an open wait; a line of
    another kind changes nothing. The key of a new wait whose line has its own time of the last 10 minutes, or up to
    1 minute after now (the line was written after the run took its clock), or None:
    a line with no usable time, or older, needs still_open before its first push."""
    item, kind, line_t = ev["item"], ev["kind"], pages._time(ev.get("time"))
    t = line_t if line_t and now - LATE <= line_t <= now else now  # a time out of range would stop each run here
    if kind == "wait" and isinstance(ev.get("key"), str):
        ref, case = ev["key"], ev.get("case")
    elif kind == "ready" and ev.get("tier") == "High":
        ref, case = events.key("ready", item), None
    else:
        k = f"{item}|{ev.get('ref')}"
        if k in ps["waits"] and kind in ("snooze", "ack", "talk"):
            respond(k, kind, t)
            if kind == "snooze":
                ps["waits"][k]["snooze"] = (t + SNOOZE).isoformat()
            elif kind == "ack":
                ps["waits"][k]["acked"] = True
        return None
    k = f"{item}|{ref}"
    if k in ps["waits"]:  # the same wait again: the first one ended
        respond(k, "ended", t)
    ps["waits"][k] = {"item": item, "kind": kind, "key": ref, "case": case, "start": t.isoformat(), "pushes": 0,
                      "last": None, "snooze": None, "acked": False}
    return k if line_t and now - RACE <= line_t <= now + SKEW else None  # never a clamped time


def _run(cfg: dict, conf: dict, nconf: dict | None, now: dt.datetime) -> tuple[int, int] | None:
    """1 run; with nconf None (pester off) it reads the lines and saves, and pushes nothing."""
    home = state.home(cfg)
    path, log = home / STATE, home / events.FILE
    if not path.exists():  # the first run: the cursor at the end, no old wait pushes; notify keeps the lines before
        end = log.stat().st_size if log.exists() else 0
        state.write_json(path, {"offset": end, "from": end, "waits": {}, "last": None, "pileup": None, "pushed": 0,
                                "unanswered": {}, "pile_last": None, "pending": []})
        return 0, 0
    ps = state.read_json(path, "pester state")
    ps.setdefault("pile_last", None)  # a state of an earlier build
    out = ps.setdefault("pending", [])  # the lines of pester-log.jsonl, saved with the change that made them
    if out and isinstance(ps.get("pending_at"), int):  # the append went through, the state write after it failed
        try:
            with open(home / LOG, "rb") as f:
                f.seek(ps["pending_at"])
                if f.read() == "".join(json.dumps(x) + "\n" for x in out).encode("utf-8"):
                    out.clear()
        except OSError:  # no log, or unreadable: the lines are not in it
            pass

    def save() -> None:
        if out:
            ps["pending_at"] = (home / LOG).stat().st_size if (home / LOG).exists() else 0  # the log before the append
        state.write_json(path, ps)
        if out:  # a failed append raises: the lines stay in the state for the next run
            with open(home / LOG, "a", encoding="utf-8", newline="\n") as f:
                f.write("".join(json.dumps(x) + "\n" for x in out))
            out.clear()
            state.write_json(path, ps)

    def respond(k: str, how: str, t: dt.datetime) -> None:
        """The first response to each push that names the wait k and has none yet."""
        for n, p in list(ps["unanswered"].items()):
            if k in p["refs"]:
                sent_at = dt.datetime.fromisoformat(p["time"])
                minutes = (t - sent_at).total_seconds() / 60 - quiet_minutes(conf, sent_at, t)
                out.append({"push": int(n), "time": t.isoformat(), "how": how, "minutes": round(max(minutes, 0), 1)})
                del ps["unanswered"][n]

    data = b""
    if log.exists():  # shortcut: a file shorter than the offset (a rotation) gives no lines; upgrade with a rotation
        with open(log, "rb") as f:
            f.seek(ps["offset"])
            data = f.read()
    fresh = set()  # the waits of the lines of this run that are of the last 10 minutes, or 1 minute after now
    for raw in data[:data.rfind(b"\n") + 1].splitlines(keepends=True):  # a tail with no line feed waits
        ps["offset"] += len(raw)
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if isinstance(ev, dict) and isinstance(ev.get("kind"), str) and isinstance(ev.get("item"), str):
            fresh.add(_read(ps, ev, now, respond))
    if nconf is None:  # off: a wait read now is checked by the first run on
        save()
        return None
    for k, w in list(ps["waits"].items()):
        # a new wait goes once even if state.json does not show it yet: the stage machine saves after the line;
        # an older line, also read late, needs state.json; answered or merged: the first run that sees it is the time
        new = k in fresh
        if not new and not notify.still_open(cfg, w):
            respond(k, "ended", now)
            del ps["waits"][k]
    gap = ps["last"] is None or now - dt.datetime.fromisoformat(ps["last"]) >= GAP
    quiet = notify.quiet(conf, now.astimezone(conf["zone"]))
    repeats = [w for w in ps["waits"].values() if w["pushes"] and not w["acked"]
               and now >= dt.datetime.fromisoformat(w["last"]) + (GAP if w["pushes"] == 1 else HOURLY)
               and (w["snooze"] is None or now >= dt.datetime.fromisoformat(w["snooze"]))]
    held = len(repeats) if quiet else 0  # a held repeat stays due: it goes at the first run after the quiet hours
    due = [w for w in ps["waits"].values() if not (w["pushes"] or w["acked"])] + ([] if quiet or not gap else repeats)
    sent = 0

    def push(title: str, body: str, priority: str, kind: str, refs: list[str]) -> None:
        nonlocal sent
        why = notify.send(nconf["command"], {"title": title, "body": body, "priority": priority, "tags": "warning",
                                             "click": nconf["page_url"] + "waits.html" if nconf["page_url"] else None})
        if why:
            raise notify.Failed(why)  # before the save: a failed send saves nothing
        ps["last"], ps["pushed"] = now.isoformat(), ps["pushed"] + 1
        out.append({"id": ps["pushed"], "time": now.isoformat(), "type": kind, "refs": refs, "priority": priority})
        if refs:
            ps["unanswered"][str(ps["pushed"])] = {"time": now.isoformat(), "refs": refs}
        sent += 1
        save()  # a later failed send of this run never sends this push again

    if due:
        due.sort(key=lambda w: dt.datetime.fromisoformat(w["start"]))
        for w in due:
            w["pushes"] += 1
            w["last"] = now.isoformat()
        push(f"Workbench: {len(due)} waiting", "\n".join(line(w, now) for w in due),
             LEVELS[min(max(w["pushes"] for w in due), len(LEVELS)) - 1], "wait",
             [f"{w['item']}|{w['key']}" for w in due])
        for w in due:
            if w["kind"] == "wait" and w["pushes"] == 1:
                events.append(cfg, "ask", w["item"], case=w["case"], key=w["key"], via="pester")
    ok = [w for w in ps["waits"].values() if not w["acked"]]  # Ack leaves the pile-up, Snooze does not
    if len(ok) >= PILE_WAITS or any(now - (start := dt.datetime.fromisoformat(w["start"])) - dt.timedelta(
            minutes=quiet_minutes(conf, start, now)) >= PILE_AGE for w in ok):
        pile = ps["pileup"] = ps["pileup"] or {"since": now.isoformat(), "last": None, "refs": []}
        pile["refs"] = [f"{w['item']}|{w['key']}" for w in ok]
        last = ps["pile_last"]  # also of a pile-up that ended: at most 1 push each 4 hours
        if not quiet and (last is None or now - dt.datetime.fromisoformat(last) >= PILE_EVERY):
            ok.sort(key=lambda w: dt.datetime.fromisoformat(w["start"]))
            by = blocks(cfg)
            pile["last"] = ps["pile_last"] = now.isoformat()
            push(f"Workbench pile-up: {len(ok)} waiting", "\n".join(
                line(w, now) + (f", blocks {' '.join('#' + i for i in by[w['item']])}" if w["item"] in by else "")
                for w in ok), "max", "pileup", pile["refs"])
    elif ps["pileup"] and not quiet:  # the end of a pile-up never sent ends with no push
        sent_once, ps["pileup"] = ps["pileup"]["last"], None
        if sent_once:
            push("Workbench pile-up cleared", f"{len(ok)} waiting", "default", "cleared", [])
    save()
    return sent, held
