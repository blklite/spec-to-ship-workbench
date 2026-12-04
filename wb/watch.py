"""`wb watch <id> [<id> ...] [--timeout SECONDS]`: block on events.jsonl until 1 item leaves running."""

from __future__ import annotations

import json
import math
import re
import sys
import time
from collections.abc import Sequence

from runner import UsageError
from wb import events, phase, state, status

DEFAULT_TIMEOUT = 21600
POLL_SECONDS = 1
STATE_SECONDS = 30
ENDING_KINDS = frozenset({"wait", "ready", "step_failed", "stop", "merge", "closed_by_hand", "budget_alert"})


def clock() -> float:
    return time.monotonic()


def sleep(seconds: float) -> None:
    time.sleep(seconds)


def item_phase(cfg: dict, st: dict, items: list[dict]) -> dict:
    """phase.phase with none of the reads that rule 5 forbids: no spec path, so no Build after read, and no run
    counters. A running item that waits for a Build after item shows ready-to-build or queued, not build-blocked."""
    return phase.phase(cfg, {**st, "spec": None, "_counters": []}, items)


def _timeout(value) -> float:
    if isinstance(value, bool):
        raise UsageError(f"watch: timeout must be a positive finite number, not {value!r}")
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise UsageError(f"watch: timeout must be a positive finite number, not {value!r}") from None
    if not (math.isfinite(seconds) and seconds > 0):
        raise UsageError(f"watch: timeout must be a positive finite number, not {value!r}")
    return seconds


def _status_line(cfg: dict, item_id: str, phase_fn, ph: dict | None = None) -> str:
    st = state.load(cfg, item_id)
    st["_folder"] = state.item_dir(cfg, item_id)
    st["_phase"] = ph if ph is not None else phase_fn(cfg, st, [])  # no status.others: it reads run counters
    return status.line(st)


def _parse_event(raw: bytes) -> tuple[str, str] | None:
    try:
        ev = json.loads(raw.decode("utf-8"))
    except ValueError:
        ev = None
    if not (
        isinstance(ev, dict)
        and isinstance(ev.get("kind"), str)
        and isinstance(ev.get("item"), (str, int))
        and not isinstance(ev.get("item"), bool)
    ):
        print(f"wb: watch: skipping bad line in {events.FILE}", file=sys.stderr)
        return None
    return ev["kind"], str(ev["item"])


def _stat_size(log) -> int:
    try:
        return log.stat().st_size
    except FileNotFoundError:
        return 0


def watch(
    cfg: dict,
    ids: Sequence[str],
    *,
    timeout=DEFAULT_TIMEOUT,
    now=None,
    wait=None,
    get_phase=None,
) -> tuple[int, str]:
    """Wait until 1 item in ids leaves running (event or 2 non-running phase checks 30s apart), or until timeout."""
    timeout_s = _timeout(timeout)
    watched = list(dict.fromkeys(ids))
    if not watched:
        raise UsageError("watch needs at least 1 item id")
    log = state.home(cfg) / events.FILE
    offset = _stat_size(log)  # before the id checks, so a line written during them still counts
    for item_id in watched:
        state.load(cfg, item_id)

    now_fn = clock if now is None else now
    wait_fn = sleep if wait is None else wait
    phase_fn = item_phase if get_phase is None else get_phase

    watched_set = set(watched)
    start = now_fn()
    deadline = start + timeout_s
    next_check = start
    streaks = {item_id: 0 for item_id in watched}

    while True:
        size = _stat_size(log)
        # shortcut: only a shorter file counts as a rotation (rule 3); a replaced file that is already as long is read from the old offset; upgrade with the rotation of events.jsonl (none exists today)
        if size < offset:
            offset = 0
        if size > offset:
            try:
                with open(log, "rb") as f:
                    f.seek(offset)
                    data = f.read()
            except FileNotFoundError:
                offset = 0
                data = b""
            cut = data.rfind(b"\n")
            if cut >= 0:
                complete = data[:cut + 1]
                offset += len(complete)
                for raw in complete.split(b"\n")[:-1]:
                    parsed = _parse_event(raw)
                    if parsed is None:
                        continue
                    kind, item_id = parsed
                    if kind in ENDING_KINDS and item_id in watched_set:
                        return 0, f"WATCH: {_status_line(cfg, item_id, phase_fn)} event={kind}"
        cur = now_fn()
        if cur >= next_check:
            for item_id in watched:
                st = state.load(cfg, item_id)
                st["_folder"] = state.item_dir(cfg, item_id)
                ph = phase_fn(cfg, st, [])
                if ph["state"] == "running":
                    streaks[item_id] = 0
                else:
                    streaks[item_id] += 1
                    if streaks[item_id] >= 2:
                        st["_phase"] = ph
                        return 0, f"WATCH: {status.line(st)} event=none"
            next_check = cur + STATE_SECONDS
        remaining = deadline - now_fn()
        if remaining <= 0:
            return 3, f"WATCH: TIMEOUT {' '.join(watched)}"
        wait_fn(min(POLL_SECONDS, remaining))


WAIT_DEFAULT_SECONDS, WAIT_MAX_SECONDS, WAIT_MAX_CAP = 540, 3600, 86400
WAIT_MCP_MAX_SECONDS, WAIT_POLL_SECONDS, WAIT_POLL_MAX = 540, 2, 60
_DIGITS = re.compile(r"[0-9]+")


def _wait_int(table: dict, key: str, default: int, upper: int) -> int:
    value = table[key] if key in table else default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper:
        raise UsageError(f"wait.{key} must be a whole number from 1 to {upper}")
    return value


def wait_config(cfg: dict) -> dict[str, int]:
    """Validate and return the [wait] config keys, checking max_seconds before keys bounded by it."""
    table = {} if (raw := cfg.get("wait")) is None else raw
    if not isinstance(table, dict):
        raise UsageError("wait must be a table")
    max_s = _wait_int(table, "max_seconds", WAIT_MAX_SECONDS, WAIT_MAX_CAP)
    default_s = _wait_int(table, "default_seconds", min(WAIT_DEFAULT_SECONDS, max_s), max_s)
    mcp_max_s = _wait_int(table, "mcp_max_seconds", min(WAIT_MCP_MAX_SECONDS, max_s), max_s)
    poll_s = _wait_int(table, "poll_seconds", WAIT_POLL_SECONDS, WAIT_POLL_MAX)
    return {"default_seconds": default_s, "max_seconds": max_s, "mcp_max_seconds": mcp_max_s, "poll_seconds": poll_s}


def _wait_timeout(value, wcfg: dict[str, int]) -> int:
    if value is None:
        return wcfg["default_seconds"]
    max_s = wcfg["max_seconds"]
    seconds = None
    if isinstance(value, int) and not isinstance(value, bool):
        seconds = value
    elif isinstance(value, str) and _DIGITS.fullmatch(value):
        try:
            seconds = int(value)
        except ValueError:
            seconds = None
    if seconds is None or not 1 <= seconds <= max_s:
        raise UsageError(f"wait: --timeout must be a whole number from 1 to {max_s}")
    return seconds


def _wait_line(cfg: dict, item_id: str, st: dict, phase_fn, was: tuple[str, str], cause: str) -> str:
    st["_folder"] = state.item_dir(cfg, item_id)
    st["_phase"] = phase_fn(cfg, st, [])
    return f"WAIT: {status.line(st)} was={was[0]}/{was[1]} cause={cause}"


def wait(cfg: dict, ids: Sequence[str], *, timeout=None, now=None, wait=None, get_phase=None) -> tuple[int, str]:
    """Block until 1 named item changes stage, status or closed state, gets an ending event, or hits the time limit."""
    wcfg = wait_config(cfg)
    timeout_s, poll_s = _wait_timeout(timeout, wcfg), wcfg["poll_seconds"]
    watched = list(dict.fromkeys(ids))
    if not watched:
        raise UsageError("wait needs at least 1 item id")

    log = state.home(cfg) / events.FILE
    offset = _stat_size(log)  # before the id checks, so a line written during them still counts
    initial = {item_id: state.load(cfg, item_id) for item_id in watched}
    now_fn = clock if now is None else now
    wait_fn = sleep if wait is None else wait
    phase_fn = item_phase if get_phase is None else get_phase

    was = {item_id: (st["stage"], st["status"], phase.closed(st["records"])) for item_id, st in initial.items()}
    for item_id in watched:
        if was[item_id][2]:
            return 0, _wait_line(cfg, item_id, initial[item_id], phase_fn, was[item_id][:2], "closed")

    watched_set = set(watched)
    deadline = now_fn() + timeout_s
    while True:
        size = _stat_size(log)
        # shortcut: only a shorter file counts as a rotation; upgrade with the rotation of events.jsonl (none exists today)
        if size < offset:
            offset = 0
        data, hits = b"", {}
        if size > offset:
            try:
                with open(log, "rb") as f:
                    f.seek(offset)
                    data = f.read()
            except FileNotFoundError:
                offset = 0
        if (cut := data.rfind(b"\n")) >= 0:
            complete = data[:cut + 1]
            offset += len(complete)
            for raw in complete.split(b"\n")[:-1]:
                parsed = _parse_event(raw)
                if parsed and parsed[0] in ENDING_KINDS and parsed[1] in watched_set:
                    hits.setdefault(parsed[1], parsed[0])

        current = {item_id: state.load(cfg, item_id) for item_id in watched}  # each state first: a missing one exits 2
        for item_id in watched:
            if item_id in hits:
                return 0, _wait_line(cfg, item_id, current[item_id], phase_fn, was[item_id][:2], f"event:{hits[item_id]}")
        for item_id in watched:  # then 1 pass in id order; on 1 item, closed before state
            st = current[item_id]
            if phase.closed(st["records"]) != was[item_id][2]:
                return 0, _wait_line(cfg, item_id, st, phase_fn, was[item_id][:2], "closed")
            if (st["stage"], st["status"]) != was[item_id][:2]:
                return 0, _wait_line(cfg, item_id, st, phase_fn, was[item_id][:2], "state")

        remaining = deadline - now_fn()
        if remaining <= 0:
            return 3, f"WAIT: TIMEOUT {' '.join(watched)} after {timeout_s} s"
        wait_fn(min(poll_s, remaining))
