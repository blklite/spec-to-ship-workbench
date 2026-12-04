"""wb usage: tokens, cost and time per role from the run folders (see wb/README.md).

It reads <state.home>/<item>/runs/<NNN>-<role>/counters.json and stdout.txt only: it writes nothing and takes
no lock. A run whose counters lack a token key or usd as a number is "no data", never 0.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from runner import UsageError
from wb import pages, state

RUN = re.compile(r"[0-9]{3}-(\S+)")
START = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(\.[0-9]+)?Z")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
CONTEXT = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
HEADER = "role\truns\tno-data\tinput\toutput\tcache-read\tcache-write\tusd\tseconds\tcontext"


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _data(counters: dict) -> bool:
    return all(_num(counters.get(k)) for k in (*TOKENS, "usd"))


def _dec(values) -> list[Decimal]:
    return [Decimal(str(v)) for v in values]  # str: the shortest repr, so 0.305 stays 0.305


def _round(d: Decimal, places: str = "1") -> str:
    return str(d.quantize(Decimal(places), rounding=ROUND_HALF_UP))


def _sep(d: Decimal | int | float) -> str:
    return f"{(d if isinstance(d, Decimal) else Decimal(str(d))).quantize(Decimal('1'), rounding=ROUND_HALF_UP):,}"


def _median(values: list[Decimal]) -> Decimal:
    s, n = sorted(values), len(values)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _start(counters):
    """(the UTC time to the second, the fraction) of counters start, or None when it is not readable."""
    s = counters.get("start")
    m = START.fullmatch(s) if isinstance(s, str) else None
    try:
        return m and (dt.datetime.strptime(m[1], "%Y-%m-%dT%H:%M:%S"), Decimal("0" + (m[2] or "")))
    except ValueError:
        return None


def _lines(path: Path):
    """Each line of a file as a JSON object, or None for a line that is not one; nothing for no file."""
    try:
        with path.open("rb") as f:
            for raw in f:
                try:
                    obj = json.loads(raw.decode("utf-8"))
                except ValueError:
                    obj = None
                yield obj if isinstance(obj, dict) else None
    except OSError:
        return


def _context(path: Path):
    """input + cache read + cache creation of the last assistant line with these 3 as numbers, else None."""
    last = None
    for obj in _lines(path):
        msg = obj.get("message") if obj and obj.get("type") == "assistant" else None
        use = msg.get("usage") if isinstance(msg, dict) else None
        if isinstance(use, dict) and all(_num(use.get(k)) for k in CONTEXT):
            last = sum(_dec(use[k] for k in CONTEXT))
    return last


def _init(path: Path):
    """(tools, mcp names, slash commands) of the system/init line 1 of stdout.txt, else None."""
    obj = next(_lines(path), None)
    if not obj or obj.get("type") != "system" or obj.get("subtype") != "init":
        return None
    tools, mcp, slash = obj.get("tools"), obj.get("mcp_servers"), obj.get("slash_commands")
    if not (isinstance(tools, list) and isinstance(mcp, list) and isinstance(slash, list)
            and all(isinstance(x, str) for x in tools + slash)
            and all(isinstance(x, dict) and isinstance(x.get("name"), str) for x in mcp)):
        return None
    return tools, [x["name"] for x in mcp], slash


def _items(home: Path, item: str | None) -> list[Path]:
    if item is not None:
        if not state.ITEM_ID.fullmatch(item) or state.RESERVED_ID.fullmatch(item) or item == state.USAGE_ID:
            raise UsageError(f"bad item id {item!r}: an item id, not usage, pr-reviews or pr-<key>-<number>")
        return [home / item]
    if not home.is_dir():
        return []
    return sorted(p for p in home.iterdir() if p.is_dir() and state.ITEM_ID.fullmatch(p.name)
                  and not state.RESERVED_ID.fullmatch(p.name) and p.name != state.USAGE_ID)


def _runs(home: Path, item: str | None, since: dt.date | None) -> list[dict]:
    runs = []
    for folder in _items(home, item):
        top = folder / "runs"
        for p in sorted(top.iterdir()) if top.is_dir() else ():
            m = RUN.fullmatch(p.name)
            if not m or not p.is_dir():
                continue
            counters = pages._json(p / "counters.json")
            counters = counters if isinstance(counters, dict) else {}
            start = _start(counters)
            if since is not None and (start is None or start[0].date() < since):
                continue
            runs.append({"role": m[1], "path": p, "counters": counters, "start": start})
    return runs


def _since(text: str | None) -> dt.date | None:
    if text is None:
        return None
    try:
        if DAY.fullmatch(text):
            return dt.date.fromisoformat(text)
    except ValueError:
        pass
    raise UsageError(f"bad --since {text!r}: a date YYYY-MM-DD")


def _row(role: str, runs: list[dict]) -> str:
    data = [r["counters"] for r in runs if _data(r["counters"])]
    cells = [role, f"{len(runs):,}", f"{len(runs) - len(data):,}"]
    for key in TOKENS:
        v = _dec(c[key] for c in data)
        cells.append(f"{_sep(_median(v))}/{_sep(sum(v))}" if v else "-")
    cells.append(_round(sum(_dec(c["usd"] for c in data)), "0.01") if data else "-")
    secs = _dec(r["counters"]["seconds"] for r in runs if _num(r["counters"].get("seconds")))
    cells.append(_round(sum(secs)) if secs else "-")
    ctx = [c for c in (_context(r["path"] / "stdout.txt") for r in runs) if c is not None]
    cells.append(_sep(_median(ctx)) if ctx else "-")
    return "\t".join(cells)


def _tools(role: str, runs: list[dict]) -> list[str]:
    latest = max(runs, key=lambda r: (r["start"] is not None, r["start"] or (dt.datetime.min, 0), str(r["path"])))
    init = _init(latest["path"] / "stdout.txt")
    if init is None:
        return [f"{role} init: no data"]
    return [f"{role} {name} {len(v)}: {', '.join(v)}" for name, v in zip(("tools", "mcp", "slash"), init)]


def lines(cfg: dict, since: str | None = None, item: str | None = None) -> list[str]:
    """The 2 tables of wb usage."""
    day = _since(since)
    runs = _runs(state.home(cfg), item, day)
    roles: dict[str, list[dict]] = {}
    for r in runs:
        roles.setdefault(r["role"], []).append(r)
    no_data = sum(not _data(r["counters"]) for r in runs)
    out = [f"USAGE: {len(runs):,} runs, {no_data:,} with no data", HEADER]
    out += [_row(role, roles[role]) for role in sorted(roles)]
    if roles:
        out.append("")
        for role in sorted(roles):
            out += _tools(role, roles[role])
    return out
