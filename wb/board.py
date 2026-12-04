"""Item ownership (`owner.json`), `wb claim`, `wb release` and `wb board` (see wb/README.md).

Each managed item holds `owner.json` in its item folder: `{"batch", "session", "limit", "active"}`.
Every read-change-write holds `state.lock_fd` on `owner.flock` of the item folder. `state.json` is never touched.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path

from runner import UsageError
from wb import deliver, events, pages, phase, run, state

FILE = "owner.json"
LOCK = "owner.flock"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
LIMIT = re.compile(r"[1-9][0-9]?")
UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
DEFAULT_STALE_HOURS = 6
DEFAULT_QUIET_HOURS = 2
DEFAULT_RUN_CAP = 6
PURGE_DAYS = 7


def now() -> dt.datetime:
    """The clock of board/owner operations; tests patch this."""
    return dt.datetime.now(dt.timezone.utc)


def utc_now() -> str:
    return now().strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(text) -> dt.datetime | None:
    if not isinstance(text, str) or not UTC.fullmatch(text):
        return None
    try:
        return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def valid_owner(data) -> dict | None:
    """Return normalized owner dict if data is a valid owner.json object, else None."""
    if not isinstance(data, dict):
        return None
    batch, session, limit, active = data.get("batch"), data.get("session"), data.get("limit"), data.get("active")
    if not (isinstance(batch, str) and NAME.fullmatch(batch)):
        return None
    if not (isinstance(session, str) and NAME.fullmatch(session)):
        return None
    if limit is not None and not (isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= 99):
        return None
    if parse_utc(active) is None:
        return None
    return {"batch": batch, "session": session, "limit": limit, "active": active}


def read_owner(folder: Path) -> dict | None:
    """Read and validate owner.json of folder; None if missing, unreadable or invalid."""
    try:
        raw = json.loads((folder / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return valid_owner(raw)


@contextmanager
def owner_lock(folder: Path):
    """Exclusive OS lock on owner.flock of an existing item folder."""
    fd = os.open(folder / LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        state.lock_fd(fd)
        try:
            yield
        finally:
            state.unlock_fd(fd)
    finally:
        os.close(fd)


def check_owner_args(owner: str | None, session: str | None, run_limit: int | None) -> None:
    """Validate --owner, --session and --run-limit combinations and values."""
    if (owner is None) != (session is None):
        raise UsageError("--owner and --session come together")
    if run_limit is not None and owner is None:
        raise UsageError("--run-limit needs --owner and --session")
    if owner is not None and not (isinstance(owner, str) and NAME.fullmatch(owner)):
        raise UsageError(f"bad --owner {owner!r}: use 1 to 64 letters, digits, ., _ and - (starting with a letter or digit)")
    if session is not None and not (isinstance(session, str) and NAME.fullmatch(session)):
        raise UsageError(f"bad --session {session!r}: use 1 to 64 letters, digits, ., _ and - (starting with a letter or digit)")
    if run_limit is not None and not (isinstance(run_limit, int) and not isinstance(run_limit, bool) and 1 <= run_limit <= 99):
        raise UsageError(f"bad --run-limit {run_limit!r}: use a whole number from 1 to 99")


def write_owner(cfg: dict, item_id: str, batch: str, session: str, run_limit: int | None) -> dict:
    """Write owner.json under owner.flock; keeps stored limit when batch is unchanged and run_limit is None."""
    folder = state.item_dir(cfg, item_id)
    with owner_lock(folder):
        cur = read_owner(folder)
        limit = run_limit if run_limit is not None else (cur["limit"] if cur is not None and cur["batch"] == batch else None)
        data = {"batch": batch, "session": session, "limit": limit, "active": utc_now()}
        state.write_json(folder / FILE, data)
        return data


def set_owner_at_intake(cfg: dict, item_id: str, batch: str, session: str, run_limit: int | None) -> None:
    """Write owner.json after WB: INTAKE OK; a failed write warns on stderr and does not fail intake."""
    try:
        write_owner(cfg, item_id, batch, session, run_limit)
    except OSError as e:
        print(f"wb: the owner time of item {item_id} was not written: {e}", file=sys.stderr)


TOUCH_COMMANDS = frozenset({"intake", "run-next", "answer", "rework", "gate", "record"})


def touch(cfg: dict, item_id: str | None) -> None:
    """Update active to now if item_id has a valid owner.json; never creates files for unowned items."""
    if not isinstance(item_id, str) or not state.ITEM_ID.fullmatch(item_id):
        return
    folder = state.home(cfg) / item_id
    path = folder / FILE
    try:
        if not path.is_file():
            return
        with owner_lock(folder):
            cur = read_owner(folder)
            if cur is None:
                return
            state.write_json(path, {**cur, "active": utc_now()})
    except OSError as e:
        print(f"wb: the owner time of item {item_id} was not written: {e}", file=sys.stderr)


def touch_command(cfg: dict, args) -> None:
    """Touch active before the 6 commands (never with --foreground)."""
    if args.command not in TOUCH_COMMANDS or getattr(args, "foreground", False):
        return
    touch(cfg, getattr(args, "id", None))


def claim(cfg: dict, item_id: str, batch: str, session: str, run_limit: int | None = None) -> tuple[int, str]:
    """Set or move the owner of an existing non-closed item."""
    check_owner_args(batch, session, run_limit)
    st = state.load(cfg, item_id)
    if phase.closed(st["records"]):
        return 1, f"WB: CLAIM REFUSE {item_id} - item {item_id} is merged or closed by hand"
    try:
        write_owner(cfg, item_id, batch, session, run_limit)
    except OSError as e:
        raise UsageError(str(e)) from e
    return 0, f"WB: CLAIM OK {item_id} {batch} {session}"


def release(cfg: dict, item_id: str) -> tuple[int, str]:
    """Remove the owner of an existing item and append 1 owner_purged event with reason released."""
    state.load(cfg, item_id)
    folder = state.item_dir(cfg, item_id)
    path = folder / FILE
    removed = None
    if path.is_file():
        try:
            with owner_lock(folder):
                cur = read_owner(folder)
                if cur is not None:
                    path.unlink()
                    removed = cur
        except OSError as e:
            raise UsageError(str(e)) from e
    if removed is not None:
        events.append(cfg, "owner_purged", item_id, owner=removed["batch"], session=removed["session"],
                      reason="released")
    return 0, f"WB: RELEASE OK {item_id}"


def _title(st: dict) -> str:
    text = " ".join(st["title"].split()) if isinstance(st.get("title"), str) else ""
    return text or "-"


def _test_hosts(cfg: dict, st: dict) -> str:
    gate_cfg = cfg.get("gate")
    if not isinstance(gate_cfg, dict):
        return "-"
    repo = deliver.repo_key(st) if isinstance(st.get("work"), dict) else "default"
    sub = gate_cfg.get(repo)
    if sub is not None and not isinstance(sub, dict):
        return "-"
    hosts = sub["hosts"] if isinstance(sub, dict) and "hosts" in sub else gate_cfg.get("hosts")
    if isinstance(hosts, list) and hosts and all(isinstance(h, str) and h for h in hosts):
        return ",".join(hosts)
    return "-"


def _on_host(st: dict, hosts: dict[str, str]) -> str:
    open_step = st.get("open_step")
    runner = open_step.get("runner") if isinstance(open_step, dict) else None
    if isinstance(runner, str) and runner:
        return hosts.get(runner) or runner
    return "-"


def _scan_events(home: Path) -> tuple[dict[str, str], dict[str, tuple[dt.datetime, int, dict]]]:
    """Return ({item_id: last event time}, {item_id: (dt, idx, newest owner_purged ev)}), skipping bad lines."""
    last: dict[str, str] = {}
    purged: dict[str, tuple[dt.datetime, int, dict]] = {}
    path = home / events.FILE
    try:
        raw_lines = path.read_bytes().splitlines()
    except OSError:
        return last, purged
    for idx, raw in enumerate(raw_lines):
        try:
            ev = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(ev, dict):
            continue
        item_id, ev_time = ev.get("item"), ev.get("time")
        ev_dt = parse_utc(ev_time)
        if not isinstance(item_id, str) or ev_dt is None:
            continue
        last[item_id] = ev_time
        if ev.get("kind") == "owner_purged" and all(isinstance(ev.get(k), str) for k in ("owner", "session", "reason")):
            prev = purged.get(item_id)
            if prev is None or (ev_dt, idx) > (prev[0], prev[1]):
                purged[item_id] = (ev_dt, idx, ev)
    return last, purged


def _purge_reason(st: dict, owner: dict, now_dt: dt.datetime, stale_hours: float, live: bool) -> str | None:
    rec = st.get("records") if isinstance(st.get("records"), dict) else {}
    if rec.get("by_hand"):
        return "closed_by_hand"
    if rec.get("merge"):
        return "merged"
    active_dt = parse_utc(owner["active"])
    if active_dt is not None and (now_dt - active_dt).total_seconds() / 3600 > stale_hours and not live:
        return "stale"
    return None


def _purge_one(cfg: dict, st: dict, first: dict, reason: str) -> dict | None:
    """Re-read under owner.flock and purge if unchanged; return remaining owner or None.

    A stale purge checks the run lock again under owner.flock, as the last check before the delete: a run that
    started after the snapshot of `lines` keeps the owner. A run that starts after this check starts after the
    purge; a command that touches `active` waits on owner.flock and finds no owner."""
    folder = st["_folder"]
    item_id = str(st["id"])
    try:
        with owner_lock(folder):
            second = read_owner(folder)
            if second != first:
                return second
            if reason == "stale" and run.holder(run.lock_path(cfg, item_id)) is not None:
                return second
            (folder / FILE).unlink()
    except OSError as e:
        print(f"wb: the owner of item {item_id} was not purged: {e}", file=sys.stderr)
        return first
    events.append(cfg, "owner_purged", item_id, owner=first["batch"], session=first["session"], reason=reason)
    return None


def _flag(st: dict, owner: dict, now_dt: dt.datetime, quiet_hours: float, live: bool) -> dict | None:
    """Return flag details when idle > quiet_hours (exact seconds), else None."""
    active_dt = parse_utc(owner["active"])
    if active_dt is None:
        return None
    idle_sec = (now_dt - active_dt).total_seconds()
    if idle_sec <= quiet_hours * 3600:
        return None
    mins = int(idle_sec // 60)
    idle = f"{mins // 60}h{mins % 60:02d}m"
    if st["status"] == "waiting":
        return {"slug": "waiting-on-owner", "label": "waiting on owner", "css": "flag-waiting", "idle": idle}
    if live:
        return {"slug": "owner-silent-run-active", "label": "owner silent, run active", "css": "flag-silent", "idle": idle}
    return {"slug": "quiet", "label": "quiet", "css": "flag-quiet", "idle": idle}


def settings(cfg: dict) -> dict:
    """Validate the [board] table; a bad value is a UsageError. Other commands do not call this."""
    if "board" not in cfg:
        table = {}
    else:
        table = cfg["board"]
        if not isinstance(table, dict):
            raise UsageError("the config key board must be a table: [board]")
    stale = table["stale_hours"] if "stale_hours" in table else DEFAULT_STALE_HOURS
    if isinstance(stale, bool) or not isinstance(stale, (int, float)) or not math.isfinite(stale) or stale <= 0:
        raise UsageError("the config key board.stale_hours must be a finite number above 0")
    quiet = table["quiet_hours"] if "quiet_hours" in table else DEFAULT_QUIET_HOURS
    if isinstance(quiet, bool) or not isinstance(quiet, (int, float)) or not math.isfinite(quiet) or quiet <= 0:
        raise UsageError("the config key board.quiet_hours must be a finite number above 0")
    cap = table["run_cap"] if "run_cap" in table else DEFAULT_RUN_CAP
    if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
        raise UsageError("the config key board.run_cap must be a whole number above 0")
    hosts = table["hosts"] if "hosts" in table else {}
    if not isinstance(hosts, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in hosts.items()):
        raise UsageError("the config key board.hosts must be a table of strings")
    presenter = table["presenter_file"] if "presenter_file" in table else ""
    if not isinstance(presenter, str):
        raise UsageError("the config key board.presenter_file must be a string")
    return {
        "stale_hours": stale,
        "quiet_hours": quiet,
        "run_cap": cap,
        "hosts": hosts,
        "presenter_file": presenter or None,
    }


def snapshot(cfg: dict, items: list[dict] | None = None, *, purge: bool = False) -> dict:
    """Single read of the board for `wb board` and `wb pages`.

    Validates `[board]` first. When purge is True, purges owners via `_purge_one`;
    when purge is False, omits every item `_purge_reason` would purge and writes nothing.
    """
    conf = settings(cfg)
    stale_hours, quiet_hours, run_cap, hosts = conf["stale_hours"], conf["quiet_hours"], conf["run_cap"], conf["hosts"]
    now_dt = now()
    home = state.home(cfg)
    raw_items = (pages.read_items(home)[0] if home.is_dir() else []) if items is None else items
    sorted_items = sorted(raw_items, key=lambda st: str(st["id"]))
    live = {str(st["id"]): run.holder(st["_folder"] / "run.lock") is not None for st in sorted_items}
    owners: dict[str, dict] = {}
    for st in sorted_items:
        item_id = str(st["id"])
        ow = read_owner(st["_folder"])
        if ow is None:
            continue
        reason = _purge_reason(st, ow, now_dt, stale_hours, live[item_id])
        if reason is not None:
            ow = _purge_one(cfg, st, ow, reason) if purge else None
        if ow is not None:
            owners[item_id] = ow
    last_time, newest_purged = _scan_events(home) if home.is_dir() else ({}, {})

    managed: list[dict] = []
    batch_groups: dict[str, list[tuple[dict, dict]]] = {}
    for st in sorted_items:
        item_id = str(st["id"])
        ow = owners.get(item_id)
        if ow is None:
            continue
        is_live = live[item_id]
        on = _on_host(st, hosts) if is_live else "-"
        tests = _test_hosts(cfg, st) if is_live else "-"
        ph = st.get("_phase") or phase.phase(cfg, st, sorted_items)
        slug = phase.slug(ph["state"])
        managed.append({
            "id": item_id,
            "title": _title(st),
            "stage": st["stage"],
            "status": st["status"],
            "state": slug,
            "batch": ow["batch"],
            "session": ow["session"],
            "on": on,
            "tests": tests,
            "last": last_time.get(item_id),
            "flag": _flag(st, ow, now_dt, quiet_hours, is_live),
        })
        batch_groups.setdefault(ow["batch"], []).append((st, ow))

    batches: list[dict] = []
    for name in sorted(batch_groups):
        group = batch_groups[name]
        ids = sorted(str(st["id"]) for st, _ in group)
        with_lim = [(str(st["id"]), ow) for st, ow in group if ow["limit"] is not None]
        if with_lim:
            newest = max(ow["active"] for _, ow in with_lim)
            lim = str(min((iid, ow["limit"]) for iid, ow in with_lim if ow["active"] == newest)[1])
        else:
            lim = "-"
        runs = sum(1 for st, _ in group if st["status"] == "running" and live[str(st["id"])])
        batches.append({"name": name, "ids": ids, "limit": lim, "runs": runs})

    total_runs = sum(1 for st in sorted_items if st["status"] == "running" and live[str(st["id"])])
    return {
        "managed": managed,
        "batches": batches,
        "total_runs": total_runs,
        "run_cap": run_cap,
        "presenter_file": conf["presenter_file"],
        "items": sorted_items,
        "owners": owners,
        "newest_purged": newest_purged,
        "now": now_dt,
    }


def _item_line(m: dict) -> str:
    extra = f" flag={m['flag']['slug']} idle={m['flag']['idle']}" if m["flag"] is not None else ""
    return (
        f"{m['id']} stage={m['stage']} status={m['status']} state={m['state']}"
        f" owner={m['batch']} session={m['session']} on={m['on']} tests={m['tests']}"
        f" last={m['last'] or '-'}{extra} title={m['title']}"
    )


def lines(cfg: dict, *, show_all: bool = False, flagged_only: bool = False) -> list[str]:
    """Build the output lines of `wb board`."""
    snap = snapshot(cfg, purge=True)
    if flagged_only:
        flagged = [_item_line(m) for m in snap["managed"] if m["flag"] is not None]
        return flagged or ["No flagged items."]

    out: list[str] = [_item_line(m) for m in snap["managed"]]

    if not out:
        out.append("No active Mr Meeseeks work.")

    if show_all:
        cutoff = dt.timedelta(days=PURGE_DAYS)
        now_dt = snap["now"]
        for st in snap["items"]:
            item_id = str(st["id"])
            if item_id in snap["owners"]:
                continue
            found = snap["newest_purged"].get(item_id)
            if found is not None and (now_dt - found[0]) <= cutoff:
                ev = found[2]
                out.append(
                    f"{item_id} purged={ev['time']} reason={ev['reason']}"
                    f" owner={ev['owner']} session={ev['session']} title={_title(st)}"
                )

    for b in snap["batches"]:
        out.append(f"batch {b['name']} items={','.join(b['ids'])} limit={b['limit']} runs={b['runs']}")

    out.append(f"runs total={snap['total_runs']}/{snap['run_cap']}")
    return out
