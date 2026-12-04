"""The usage block of `wb status`: the quota of each subscription (see wb/README.md, "Usage and quota").

A group is a harness and its subscription: claude, codex and antigravity, the adapter of a runner table. Each
source gives samples {"time", "group", "credential", "window", "used_percent", "resets_at", "source", "error"}:
used_percent is a percent, resets_at a UTC time; window is 5h, weekly or the name the source gives. A source
that fails gives 1 sample with error (1 line, no path, no token) and never stops wb. Each source runs in its own
thread and has LIMIT seconds.

The history: each snapshot appends its samples to usage/samples.jsonl of the state home, at each `wb status` with no
id (trigger status) and at the start and the end of each step of run-next (trigger step-start, step-end, with item,
step and adapter). The lines stay for all time; each append is 1 os.write under the OS lock of state.lock_fd, and a
failed append warns on stderr and never stops wb.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from runner import UsageError, config
from wb import state, status

GROUPS = ("claude", "codex", "antigravity")
ROLES = ("builder", "reviewer", "rework", "spec-checker", "product-owner", "architect", "agentic-reviewer",
         "second-reviewer")
LIMIT = 20  # seconds of each source
CLAUDE_CREDENTIALS = ("claude-token", "review-token")  # every step stream is claude-token, so far (wb/README.md)
CLAUDE_WINDOWS = {"five_hour": "5h", "seven_day": "weekly"}  # the other weekly windows keep their names
CODEX_WINDOWS = {300: "5h", 10080: "weekly"}  # window_minutes
AGY_HOME = "~/.config/workbench/antigravity-home"
FILE = "samples.jsonl"
CODEX_FRESH = dt.timedelta(minutes=60)  # older session data gets a probe, in wb status only
PROBE = "Reply with the single word: ok"


class SourceError(Exception):
    """A failed source: the text is 1 line with no path and no token."""


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(v) -> str | None:
    return _iso(dt.datetime.fromtimestamp(v, dt.timezone.utc)) if isinstance(v, (int, float)) else None


def _time(v) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(v)
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _utc_text(v) -> str | None:
    t = _time(v)
    return _iso(t) if t else None


def _sample(group, credential, window, used, resets_at, source, error=None) -> dict:
    return {"group": group, "credential": credential, "window": window, "used_percent": used,
            "resets_at": resets_at, "source": source, "error": error}


def _last_json(path: Path, test) -> dict | None:
    """The last JSON line of path for which test is true."""
    for raw in reversed(path.read_bytes().splitlines()):
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if isinstance(ev, dict) and test(ev):
            return ev
    return None


def claude(cfg: dict, now: dt.datetime, probe: bool) -> list[dict]:
    """The newest rate_limit_event of the step streams in the state home; no token is read and no call made."""
    def mtime(p):
        try:
            return p.stat().st_mtime
        except OSError:  # a run folder deleted after the glob
            return 0.0
    streams = sorted(state.home(cfg).glob("*/runs/*/stdout.txt"), key=mtime, reverse=True)
    for path in streams:
        try:
            ev = _last_json(path, lambda e: e.get("type") == "rate_limit_event")
        except FileNotFoundError:
            continue
        if ev:
            windows = ev["rate_limit_info"]["unifiedWindows"]
            return [_sample("claude", "claude-token", CLAUDE_WINDOWS.get(name, name), w["utilization"] * 100,
                            _epoch(w.get("resetsAt")), "claude-stream") for name, w in windows.items()]
    return []


def _codex_newest() -> tuple[dict | None, dt.datetime | None]:
    """(rate_limits, its time) of the newest session file of the runner user; (None, None) with no file."""
    root = Path.home() / ".codex" / "sessions"
    files = sorted(root.glob("**/*.jsonl"), key=lambda p: p.stat().st_mtime) if root.is_dir() else []
    if not files:
        return None, None
    mtime = dt.datetime.fromtimestamp(files[-1].stat().st_mtime, dt.timezone.utc)
    ev = _last_json(files[-1], lambda e: isinstance((e.get("payload") or {}).get("rate_limits"), dict))
    if ev is None:
        return None, mtime
    return ev["payload"]["rate_limits"], _time(ev.get("timestamp")) or mtime


def _codex_probe() -> None:
    """1 short codex exec in a read-only sandbox and an empty temp folder: it writes a session with rate_limits."""
    exe = shutil.which("codex")
    if exe is None:
        raise SourceError("codex is not on PATH")
    with tempfile.TemporaryDirectory() as folder:
        p = subprocess.run([exe, "exec", "--skip-git-repo-check", "-s", "read-only", "-C", folder, PROBE],
                           cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, timeout=LIMIT)
    if p.returncode != 0:
        raise SourceError(f"the codex probe exited {p.returncode}")


def codex(cfg: dict, now: dt.datetime, probe: bool) -> list[dict]:
    """rate_limits of the newest session; with probe, a probe first when that data is older than CODEX_FRESH."""
    limits, at = _codex_newest()
    source = "codex-session"
    if probe and (limits is None or now - at > CODEX_FRESH):
        _codex_probe()
        limits, at = _codex_newest()
        source = "codex-probe"
    if limits is None:
        raise SourceError("no rate_limits in the newest codex session")
    credential = limits.get("limit_id") if isinstance(limits.get("limit_id"), str) else "codex"
    out = []
    for key in ("primary", "secondary"):
        w = limits.get(key)
        if isinstance(w, dict):
            minutes = w.get("window_minutes")
            out.append(_sample("codex", credential, CODEX_WINDOWS.get(minutes, f"{minutes}m"), w["used_percent"],
                               _epoch(w.get("resets_at")), source))
    return out


def agy_home(cfg: dict) -> Path:
    conf = cfg.get("usage", {})
    home = conf.get("antigravity_home", AGY_HOME) if isinstance(conf, dict) else None
    if not isinstance(home, str) or not Path(home).expanduser().is_absolute():
        raise SourceError("bad usage.antigravity_home")  # never the value
    return Path(home).expanduser()


def antigravity(cfg: dict, now: dt.datetime, probe: bool) -> list[dict]:
    """`agy -p /usage` with HOME set to the Antigravity home; no file of that home is read here."""
    home = agy_home(cfg)
    if not home.is_dir():
        raise SourceError("no sign-in home")
    exe = Path.home() / ".local" / "bin" / "agy"
    if not exe.is_file():
        raise SourceError("agy is not installed")
    p = subprocess.run([str(exe), "-p", "/usage", "--output-format", "json"], env={**os.environ, "HOME": str(home)},
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=LIMIT)
    if p.returncode != 0:
        raise SourceError(f"agy exited {p.returncode}")
    data = json.loads(p.stdout)
    if data.get("status") != "SUCCESS":
        raise SourceError("agy gave no SUCCESS")
    return [_sample("antigravity", g["name"], b["window"], (1 - b["remaining_fraction"]) * 100,
                    _utc_text(b.get("reset_time")), "agy")
            for g in data["command"]["data"]["groups"] for b in g["buckets"]]


SOURCES = {"claude": claude, "codex": codex, "antigravity": antigravity}


def _why(e: BaseException) -> str:
    if isinstance(e, SourceError):
        return str(e)
    if isinstance(e, (subprocess.TimeoutExpired, TimeoutError)):
        return f"no answer in {LIMIT} s"
    if isinstance(e, OSError):
        return e.strerror or type(e).__name__  # strerror holds no path
    return f"bad data ({type(e).__name__})"


def snapshot(cfg: dict, probe: bool = False, now: dt.datetime | None = None) -> list[dict]:
    """The samples of every source, each in its own daemon thread: a source that hangs never holds wb."""
    now = now or dt.datetime.now(dt.timezone.utc)
    got = {}

    def run(group, fn):
        try:
            got[group] = fn(cfg, now, probe)
        except BaseException as e:  # noqa: BLE001: a source never stops wb
            got[group] = e

    threads = [threading.Thread(target=run, args=(g, fn), daemon=True) for g, fn in SOURCES.items()]
    for t in threads:
        t.start()
    end = time.monotonic() + LIMIT  # not now: a test gives a clock of the past
    for t in threads:
        t.join(max(0.0, end - time.monotonic()))
    out = []
    for group in SOURCES:
        res = got.get(group, TimeoutError())
        if isinstance(res, list):
            out += res
        else:
            out.append(_sample(group, None, None, None, None, group, _why(res)))
    return [{"time": _iso(now), **_current(s, now)} for s in out]


def _current(s: dict, now: dt.datetime) -> dict:
    """A window whose reset time has passed (now or before) is not current: no used_percent, so the text shows
    not reported and the hits and the trend leave it out; the reset time stays in the sample."""
    t = _time(s["resets_at"])
    return {**s, "used_percent": None} if t is not None and t <= now else s


def path(cfg: dict) -> Path:
    return state.home(cfg) / "usage" / FILE


def record(cfg: dict, samples: list[dict], **fields) -> bool:
    """Append the samples, each with fields, as in events.append; False after a warning on stderr."""
    data = "".join(json.dumps({**s, **fields}) + "\n" for s in samples).encode("utf-8")
    if not data:
        return True
    try:
        path(cfg).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path(cfg), os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        try:
            state.lock_fd(fd)
            try:
                os.write(fd, data)
            finally:
                state.unlock_fd(fd)
        finally:
            os.close(fd)
    except OSError as e:
        print(f"wb: the usage samples were not written: {e}", file=sys.stderr)
        return False
    return True


def sample(cfg: dict, trigger: str, **fields) -> None:
    """1 snapshot with no Codex probe into the history; it never stops a step."""
    try:
        record(cfg, snapshot(cfg), trigger=trigger, **fields)
    except Exception as e:  # noqa: BLE001
        print(f"wb: the usage samples were not written: {_why(e)}", file=sys.stderr)


def read(cfg: dict) -> list[dict]:
    """The samples of the history; a line that is not a sample is left out."""
    try:
        raw = path(cfg).read_bytes()
    except FileNotFoundError:
        return []
    except OSError as e:  # the history must not stop the status: the hits and the trend show none
        print(f"wb: the usage samples were not read: {e.strerror}", file=sys.stderr)
        return []
    out = []
    for line in raw.splitlines():
        try:
            s = json.loads(line)
        except ValueError:
            continue
        if isinstance(s, dict) and isinstance(s.get("group"), str) and isinstance(s.get("time"), str):
            out.append(s)
    return out


def _local(v, tz) -> dt.datetime | None:
    """v in the zone tz; None when it is no time or out of range there (0001-01-01T00:00:00Z)."""
    t = _time(v)
    try:
        return t.astimezone(tz) if t else None
    except (OverflowError, ValueError):
        return None


def _reset(v, tz) -> str:
    from wb import pages  # here: pages imports machine, which imports this module
    t = _local(v, tz)
    if t is None:
        return ""
    return (f", resets {pages.MONTHS[t.month - 1]} {t.day}, {t.hour % 12 or 12}:{t.minute:02d}"
            f" {'AM' if t.hour < 12 else 'PM'} {t.tzname()}")


def _window(samples: list[dict], window: str, tz) -> str:
    s = next((s for s in samples if s["window"] == window), None)
    if s is None or s["used_percent"] is None:
        return f"{window} not reported"
    return f"{window} {status.percent(s['used_percent'])} used{_reset(s['resets_at'], tz)}"


def quota_lines(samples: list[dict], group: str, tz) -> list[str]:
    """1 line for each credential of group: the 5h and weekly percent used and the local reset times."""
    mine = [s for s in samples if s["group"] == group]
    errors = [s["error"] for s in mine if s["error"]]
    if errors:
        return [f"  {group}: unavailable: {errors[0]}"]
    credentials = list(dict.fromkeys([*(CLAUDE_CREDENTIALS if group == "claude" else ()),
                                      *(s["credential"] for s in mine)]))
    if not credentials:
        return [f"  {group}: not reported"]
    return [f"  {group} {c}: {_window([s for s in mine if s['credential'] == c], '5h', tz)};"
            f" {_window([s for s in mine if s['credential'] == c], 'weekly', tz)}" for c in credentials]


def group_of(cfg: dict, runner: str) -> str:
    """The adapter of the runner table; unknown for a removed runner."""
    try:
        return config.runner_config(cfg, runner)["adapter"]
    except UsageError:
        return "unknown"


def _end_day(step: dict, tz) -> dt.date | None:
    """The local day of the end of a step, from counters.json of its run folder; None when it has none."""
    try:
        end = _time(json.loads((Path(step["run_folder"]) / "counters.json").read_bytes()).get("end"))
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    return end.astimezone(tz).date() if end else None


def counts(cfg: dict, items: list[dict], tz=dt.timezone.utc) -> dict:
    """For each group with a step: the item ids, the steps of each role, the token totals of the steps and the
    steps of each local day."""
    out = {}
    for st in items:
        for s in st["steps"]:
            c = out.setdefault(group_of(cfg, s["runner"]), {"items": set(), "roles": dict.fromkeys(ROLES, 0),
                                                            "tokens": dict.fromkeys(status.TOKENS, 0), "days": {}})
            day = _end_day(s, tz)
            if day:
                c["days"][day] = c["days"].get(day, 0) + 1
            c["items"].add(st["id"])
            c["roles"][s["role"]] = c["roles"].get(s["role"], 0) + 1
            for k in status.TOKENS:
                c["tokens"][k] += s["tokens"].get(k) or 0
    return out


def count_line(group: str, c: dict | None) -> str:
    c = c or {"items": (), "roles": dict.fromkeys(ROLES, 0), "tokens": dict.fromkeys(status.TOKENS, 0)}
    return (f"  {group} steps: items {status.num(len(c['items']))};"
            f" {', '.join(f'{r} {status.num(n)}' for r, n in c['roles'].items())};"
            f" tokens {', '.join(f'{k} {status.num(n)}' for k, n in c['tokens'].items())}")


def _used(s: dict):
    u = s.get("used_percent")
    return u if isinstance(u, (int, float)) and not isinstance(u, bool) else None


def hits(samples: list[dict], now: dt.datetime) -> dict:
    """The limit hits of each group: a sample at 100.0% used or more; 1 window counts 1 time, by group,
    credential, window and reset time, dated by its first sample. 5h: in the last 7 and 30 days; weekly: all."""
    first = {}
    for s in samples:
        t = _time(s.get("time"))
        if s.get("window") in ("5h", "weekly") and (_used(s) or 0) >= 100.0 and t is not None:
            key = (s["group"], s.get("credential"), s["window"], s.get("resets_at"))
            first[key] = min(first.get(key, t), t)
    out = {}
    for (group, _, window, _), t in first.items():
        c = out.setdefault(group, {7: 0, 30: 0, "weekly": 0})
        if window == "weekly":
            c["weekly"] += 1
            continue
        for days in (7, 30):
            if now - dt.timedelta(days=days) < t <= now:
                c[days] += 1
    return out


def hits_line(group: str, c: dict | None) -> str:
    c = c or {7: 0, 30: 0, "weekly": 0}
    return (f"  {group} hits: 5h {status.num(c[7])} in 7 days, {status.num(c[30])} in 30 days;"
            f" weekly {status.num(c['weekly'])} in all")


def trend_line(group: str, samples: list[dict], c: dict | None, tz, today: dt.date) -> str:
    """The 7 days before today: the highest weekly percent of the group and its steps on each day."""
    from wb import pages
    top = {}
    for s in samples:
        t = _local(s.get("time"), tz)
        if s.get("group") == group and s.get("window") == "weekly" and _used(s) is not None and t is not None:
            day = t.date()
            top[day] = max(top.get(day, _used(s)), _used(s))
    days = [today - dt.timedelta(days=n) for n in range(7, 0, -1)]
    return f"  {group} trend: " + "; ".join(
        f"{pages.MONTHS[d.month - 1]} {d.day} weekly {status.percent(top[d]) if d in top else 'not reported'},"
        f" steps {status.num((c or {}).get('days', {}).get(d, 0))}" for d in days)


def block(cfg: dict, items: list[dict], now: dt.datetime | None = None) -> list[str]:
    """The usage block at the end of `wb status` with no id: for each group its quota lines and its counts; a step
    of another adapter or of a removed runner adds a row with its counts only."""
    from wb import pages
    try:
        tz = pages.zone(cfg)
    except UsageError:  # a bad pages.time_zone must not stop the status: the block shows UTC
        tz = dt.timezone.utc
    now = now or dt.datetime.now(dt.timezone.utc)
    samples = snapshot(cfg, probe=True, now=now)
    record(cfg, samples, trigger="status")
    history = read(cfg)
    steps, hit, today = counts(cfg, items, tz), hits(history, now), now.astimezone(tz).date()
    lines = ["usage:"]
    for group in GROUPS:
        lines += [*quota_lines(samples, group, tz), count_line(group, steps.get(group)),
                  hits_line(group, hit.get(group)), trend_line(group, history, steps.get(group), tz, today)]
    return lines + [count_line(g, steps[g]) for g in sorted(set(steps) - set(GROUPS))]
