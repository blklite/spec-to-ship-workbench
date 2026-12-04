"""`wb tokens`: the tokens and usd of the wb runs and the registered Meeseeks sessions (see wb/README.md).

A run record is 1 runs/<NNN>-<role>/counters.json of an item (runcost): its batch is owner.json of the item, else
the owner of its newest owner_purged event, else "-". A session record is 1 line of tokens.sessions_file, which
`wb tokens import` appends from the stdin that cost/session_usage.py push sends; its item is "-". A record with a
missing number is no data: counted, never 0. A session record with no message id counts only while its session
has no usage record; the lines of 1 message count once, with the largest value of each number.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
from decimal import Decimal
from pathlib import Path

from runner import UsageError
from wb import board, notify, pages, runcost, spec_answer, state

GROUPS = ("item", "batch", "role", "model", "day", "week")
SESSION_ROLES = ("main", "batch", "runner")
USAGE = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
NAMES = ("sessionId", "timestamp", "id", "model", "batch", "role", *USAGE, "usd")  # each field of a session record
ID = re.compile(r"[A-Za-z0-9_-]{1,128}")  # a session or message id: also a glob part, so no / . * ? [
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
HEAD = ("runs", "sessions", "no-data", "input", "output", "cache-read", "cache-write", "usd")
DEFAULTS = {
    "sessions_file": "~/.local/state/workbench/token-sessions.jsonl",
    "register_file": "~/.config/workbench/token-sessions.toml",
    "weekly_day": "Mon",
    "weekly_time": "07:00",
    "merge_line": "Tokens: input {input}, output {output}, cache-read {cache_read}, cache-write {cache_write},"
                  " usd {usd}, rounds {rounds}, runs {runs} ({no_data} with no data)",
    "weekly_title": "Workbench tokens, week {week}: ${usd}",
    "weekly_body": "{runs} runs and {sessions} session records. Input {input}, output {output}, cache-read"
                   " {cache_read}, cache-write {cache_write}. {no_data} with no data. Top batches: {top}.",
}
SUMS = {"input", "output", "cache_read", "cache_write", "usd", "runs", "sessions", "no_data"}
FIELDS = {"merge_line": SUMS - {"sessions"} | {"rounds"}, "weekly_title": {"week", "usd"},
          "weekly_body": SUMS - {"usd"} | {"top"}}
TOP = 3


def settings(cfg: dict) -> dict:
    """The paths, the day and the time of [tokens], with their defaults; a bad value is a usage error."""
    conf = cfg.get("tokens")
    conf = conf if isinstance(conf, dict) else {}
    out = {}
    for key in ("sessions_file", "register_file"):
        v = conf.get(key, DEFAULTS[key])
        if not (isinstance(v, str) and v.strip()):
            raise UsageError(f"tokens.{key} must be a file path")
        out[key] = Path(v).expanduser()
    if conf.get("weekly_day", DEFAULTS["weekly_day"]) not in DAYS:
        raise UsageError(f"tokens.weekly_day must be 1 of {', '.join(DAYS)}")
    t = conf.get("weekly_time", DEFAULTS["weekly_time"])
    if not (isinstance(t, str) and re.fullmatch(notify.HM, t)):
        raise UsageError('tokens.weekly_time must be "HH:MM"')
    out.update(weekly_day=conf.get("weekly_day", DEFAULTS["weekly_day"]), weekly_time=t)
    return out


def texts(cfg: dict) -> dict:
    """The 3 texts of [tokens]; a text without exactly the placeholders of its default, or that does not format with
    values of the types its callers pass, warns and gives the default."""
    conf = cfg.get("tokens")
    conf = conf if isinstance(conf, dict) else {}
    samples = {**totals([]), "rounds": 1, "week": "2026-W01", "top": "none"}  # the str and int of the callers
    out = {}
    for key, fields in FIELDS.items():
        v = conf.get(key, DEFAULTS[key])
        if not (isinstance(v, str) and v.strip() and "\n" not in v and "\r" not in v
                and spec_answer._fields(v) == fields and _formats(v, samples)):
            print(f"wb: tokens.{key} needs exactly the placeholders of its default: the default is used",
                  file=sys.stderr)
            v = DEFAULTS[key]
        out[key] = v
    return out


def _formats(text: str, samples: dict) -> bool:
    try:
        text.format(**samples)
    except (ValueError, TypeError):
        return False
    return True


def _entry(item, batch, role, model, day, kind, numbers, usd) -> dict:
    data = all(runcost._num(v) for v in numbers) and runcost._num(usd)
    week = "-" if day is None else "{}-W{:02d}".format(*day.isocalendar()[:2])
    return {"item": item, "batch": batch, "role": role, "model": model if isinstance(model, str) and model else "-",
            "day": day, "week": week, "kind": kind, "data": data,
            "tokens": runcost._dec(numbers) if data else None, "usd": Decimal(str(usd)) if data else None}


def runs(cfg: dict, item: str | None = None) -> list[dict]:
    """1 entry for each run of the items, or of 1 item."""
    home = state.home(cfg)
    purged = board._scan_events(home)[1]
    batches: dict[Path, str] = {}

    def batch(folder: Path) -> str:
        if folder not in batches:
            owner = board.read_owner(folder)
            batches[folder] = owner["batch"] if owner else purged[folder.name][2]["owner"] \
                if folder.name in purged else "-"
        return batches[folder]

    out = []
    for r in runcost._runs(home, item, None):
        c, folder = r["counters"], r["path"].parent.parent
        out.append(_entry(folder.name, batch(folder), r["role"], c.get("model"),
                          r["start"][0].date() if r["start"] else None, "run",
                          [c.get(k) for k in runcost.TOKENS], c.get("usd")))
    return out


def problem(obj) -> str | None:
    """Why obj is no session record, or None; the reason never holds a value."""
    if not isinstance(obj, dict):
        return "not a JSON object"
    if set(obj) - set(NAMES):
        return "a field that a usage record does not have"
    if not (isinstance(obj.get("sessionId"), str) and ID.fullmatch(obj["sessionId"])):
        return "sessionId must be an id"
    t = obj.get("timestamp")
    if not (isinstance(t, str) and pages._time(t) and t.endswith("Z")):
        return "timestamp must be an ISO time in UTC"
    if not pages._ascii(obj.get("model"), 100):
        return "model must be 1 to 100 printable ASCII characters"
    if not (isinstance(obj.get("batch"), str) and board.NAME.fullmatch(obj["batch"])):
        return "batch must be a batch name"
    if obj.get("role") not in SESSION_ROLES:
        return f"role must be 1 of {', '.join(SESSION_ROLES)}"
    numbers = [k for k in (*USAGE, "usd") if k in obj]
    if any(not (runcost._num(obj[k]) and obj[k] >= 0) for k in numbers):
        return "a number must be finite and not negative"
    if "id" not in obj:
        return "numbers need a message id" if numbers else None
    if not (isinstance(obj["id"], str) and ID.fullmatch(obj["id"])):
        return "id must be a message id"
    return None if all(k in obj for k in USAGE) else "a message id needs the 4 token numbers"


def _larger(old: dict, new: dict) -> bool:
    """True when 1 token number of new is larger than in old (a later snapshot of a streamed message), or new has the
    usd that old lacks (its model got a price)."""
    return any(new.get(k, 0) > old.get(k, 0) for k in USAGE) or ("usd" in new and "usd" not in old)


def _merge(old: dict, new: dict) -> dict:
    """The record of old with the largest value of each number of old and new (usd only when one has it)."""
    out = {**old, **{k: max(old[k], new[k]) for k in USAGE if k in old and k in new}}
    if "usd" in new:
        out["usd"] = max(old.get("usd", new["usd"]), new["usd"])
    return out


def sessions(cfg: dict) -> list[dict]:
    """1 entry for each message of tokens.sessions_file, with the largest value of each number of its lines; a
    no-data line of a session with usage lines drops out."""
    recs: dict[tuple, dict] = {}
    for o in runcost._lines(settings(cfg)["sessions_file"]):
        if problem(o) is None:
            key = (o["sessionId"], o.get("id"))
            recs[key] = _merge(recs[key], o) if key in recs else o
    used = {r["sessionId"] for r in recs.values() if "id" in r}
    return [_entry("-", r["batch"], r["role"], r["model"], pages._time(r["timestamp"]).date(), "session",
                   [r.get(k) for k in USAGE], r.get("usd"))
            for r in recs.values() if "id" in r or r["sessionId"] not in used]


def _write_all(fd: int, data: bytes) -> None:
    """All of data at the end of fd, or an OSError; os.write may write part of the bytes."""
    while data:
        n = os.write(fd, data)
        if n <= 0:
            raise OSError("a write of 0 bytes")
        data = data[n:]


def entries(cfg: dict, item: str | None = None) -> list[dict]:
    return runs(cfg, item) + (sessions(cfg) if item is None else [])


def totals(es: list[dict]) -> dict:
    """The format fields of a list of entries: the 4 token sums and usd of the entries with data, and the counts."""
    data = [e for e in es if e["data"]]
    sums = [sum((e["tokens"][i] for e in data), Decimal(0)) for i in range(4)]
    return {**{k: runcost._sep(v) for k, v in zip(("input", "output", "cache_read", "cache_write"), sums)},
            "usd": runcost._round(sum((e["usd"] for e in data), Decimal(0)), "0.01"),
            "runs": runcost._sep(sum(e["kind"] == "run" for e in es)),
            "sessions": runcost._sep(sum(e["kind"] == "session" for e in es)),
            "no_data": runcost._sep(len(es) - len(data))}


def _cells(es: list[dict]) -> list[str]:
    t = totals(es)
    return [t[k] for k in ("runs", "sessions", "no_data", "input", "output", "cache_read", "cache_write", "usd")]


def rows(es: list[dict], by: str) -> list[list[str]]:
    groups: dict[str, list[dict]] = {}
    for e in es:
        groups.setdefault(str(e[by] or "-"), []).append(e)
    return [[k, *_cells(groups[k])] for k in sorted(groups)]


def _date(text: str | None, flag: str) -> dt.date | None:
    if text is None:
        return None
    try:
        if runcost.DAY.fullmatch(text):
            return dt.date.fromisoformat(text)
    except ValueError:
        pass
    raise UsageError(f"bad {flag} {text!r}: a date YYYY-MM-DD")


def within(es: list[dict], lo: dt.date | None, hi: dt.date | None) -> list[dict]:
    """The entries whose UTC day is in [lo, hi]; with a bound, an entry with no day drops out."""
    if lo is None and hi is None:
        return es
    return [e for e in es if e["day"] and (lo is None or e["day"] >= lo) and (hi is None or e["day"] <= hi)]


def report(cfg: dict, since: str | None = None, until: str | None = None, by: list[str] | None = None,
           item: str | None = None) -> list[str]:
    """The tables of wb tokens: for each grouping a header line and 1 tab-separated row for each group."""
    es = within(entries(cfg, item), _date(since, "--since"), _date(until, "--until"))
    out: list[str] = []
    for g in by or GROUPS:
        out += ([""] if out else []) + ["\t".join((g, *HEAD))] + ["\t".join(r) for r in rows(es, g)]
    return out


def merge_line(cfg: dict, st: dict) -> str:
    """The token line of the merge comment of an item, from its runs."""
    return texts(cfg)["merge_line"].format(**totals(runs(cfg, st["id"])), rounds=st["rounds_used"])


def import_(cfg: dict, stream) -> int:
    """Append the new good lines of stream to tokens.sessions_file, under its lock; a bad line is refused whole. A
    line of a stored (sessionId, id) is new when 1 of its token numbers is larger, or it adds usd. Each line is
    written whole or cut off again. 0, or 1 when a line was refused or a write failed."""
    path = settings(cfg)["sessions_file"]
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    added = dup = refused = 0
    failed = False
    try:
        state.lock_fd(fd)
        seen: dict[tuple, dict] = {}  # the largest numbers of each (sessionId, id) stored or added
        for o in runcost._lines(path):
            if problem(o) is None:
                key = (o.get("sessionId"), o.get("id"))
                seen[key] = _merge(seen[key], o) if key in seen else o
        new = []
        for n, raw in enumerate(stream.read().splitlines(), 1):
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw.decode("utf-8"))
            except ValueError:  # UnicodeDecodeError is a ValueError
                obj = None
            why = problem(obj)
            if why:
                print(f"wb: tokens import: stdin line {n} refused: {why}", file=sys.stderr)
                refused += 1
            elif (key := (obj["sessionId"], obj.get("id"))) in seen and not _larger(seen[key], obj):
                dup += 1
            else:
                seen[key] = _merge(seen[key], obj) if key in seen else obj
                new.append(json.dumps({k: obj[k] for k in NAMES if k in obj}) + "\n")
        for line in new:
            end = os.lseek(fd, 0, os.SEEK_END)
            try:
                _write_all(fd, line.encode("utf-8"))
            except OSError as e:
                os.ftruncate(fd, end)  # no part line: the next record would join it
                print(f"wb: tokens import: cannot write {path}: {type(e).__name__}", file=sys.stderr)
                failed = True
                break
            added += 1
    finally:
        os.close(fd)
    print(f"TOKENS IMPORT: added={added:,} duplicate={dup:,} refused={refused:,}")
    return 1 if refused or failed else 0


def weekly(cfg: dict, ns: dict, local: dt.datetime, push, click: str | None) -> None:
    """1 push for the last full week at the first run at or after tokens.weekly_day and weekly_time (local); the
    stamp tokens_week of the notify state stops a repeat. With no stamp (a new notify state, or one of a notify
    before tokens), a run before the slot of its own week sends nothing and a run at or after it sends. Only a send
    stamps a week."""
    s = settings(cfg)
    monday = local.date() - dt.timedelta(days=local.weekday())
    slot = dt.datetime.combine(monday + dt.timedelta(days=DAYS.index(s["weekly_day"])), notify._hm(s["weekly_time"]),
                               local.tzinfo)
    if slot > local:
        if "tokens_week" not in ns:  # no stamp: wait for the slot of this week, never a week further back
            return
        slot -= dt.timedelta(days=7)
    first = slot.date() - dt.timedelta(days=slot.weekday() + 7)  # the Monday of the week before the slot
    week = "{}-W{:02d}".format(*first.isocalendar()[:2])
    if ns.get("tokens_week", "") >= week:
        return
    # shortcut: the week holds the UTC days of the local week; upgrade if a few hours at its ends matter
    es = within(entries(cfg), first, first + dt.timedelta(days=6))
    t = totals(es)
    usd: dict[str, Decimal] = {}
    for e in es:
        usd[e["batch"]] = usd.get(e["batch"], Decimal(0)) + (e["usd"] if e["data"] else 0)
    top = sorted(usd, key=lambda b: (-usd[b], b))[:TOP]
    t["top"] = ", ".join(f"{b} ${runcost._round(usd[b], '0.01')}" for b in top) or "none"
    words = texts(cfg)
    push(words["weekly_title"].format(week=week, usd=t["usd"]), words["weekly_body"].format(**t), "default", "workbench",
         lambda: ns.update(tokens_week=week), click)


PERIODS = (("7 days", 7, "day"), ("30 days", 30, "day"), ("12 weeks", None, "week"))


def page_body(cfg: dict, today: dt.date) -> str:
    """The body of tokens.html: 1 <details> block for each period, the 7-day block open."""
    es = entries(cfg)
    out = []
    for title, days, last in PERIODS:
        lo = today - dt.timedelta(days=days - 1) if days else today - dt.timedelta(days=today.weekday() + 77)
        part = within(es, lo, today)
        tables = "".join(f"<h3>By {g}</h3>\n" + pages.table((g.capitalize(), *HEAD), rows(part, g))
                         for g in ("batch", "item", "role", "model", last))
        out.append(f"<details{' open' if days == 7 else ''}>\n<summary>{title}</summary>\n{tables}</details>\n")
    return "".join(out)
