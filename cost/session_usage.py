#!/usr/bin/env python3
"""The token usage of the registered Claude Code sessions, sent to `wb tokens import` (see wb/README.md, tokens).

    session_usage.py register --batch <name> --role main|batch|runner
    session_usage.py push

register adds the calling session (env CLAUDE_CODE_SESSION_ID, the transcript id, and CLAUDE_CODE_HOST_SESSION_ID)
to tokens.register_file. push reads only the transcripts of the registered sessions,
~/.claude/projects/*/<id>.jsonl and ~/.claude/projects/*/<id>/subagents/*.jsonl. Of each line with a usage it keeps
only sessionId, timestamp, message.id, message.model and the 4 token numbers, merged by message id (the largest
value of each, as cost.py), and adds batch, role and usd (prices.json). It never keeps, prints or sends
message.content or any other text: an error names a path and a line number only. A transcript that cannot
be read is SKIPPED by its path, and push exits 1. A session with no usage line is
1 record with no numbers. The records go as JSON lines on the stdin of ssh <pages.wb_host> <pages.wb_command> tokens
import.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "cost")]
import cost  # noqa: E402
from runner import UsageError, config  # noqa: E402
from wb import board, pages, runcost, state, tokens  # noqa: E402

SESSION = "CLAUDE_CODE_SESSION_ID"
HOST = "CLAUDE_CODE_HOST_SESSION_ID"
WB_COMMAND = "python -m wb"


def registered(path: Path) -> list[dict]:
    """The good [[session]] entries of the register; none when it is missing."""
    try:
        with path.open("rb") as f:
            rows = tomllib.load(f).get("session", [])
    except FileNotFoundError:
        return []
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise UsageError(f"cannot read the register {path}: {type(e).__name__}") from e
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str) and tokens.ID.fullmatch(r["id"])
            and isinstance(r.get("host"), str) and (r["host"] == "" or tokens.ID.fullmatch(r["host"]))
            and isinstance(r.get("batch"), str) and board.NAME.fullmatch(r["batch"])
            and r.get("role") in tokens.SESSION_ROLES]


def register(cfg: dict, batch: str, role: str) -> str:
    sid, host = os.environ.get(SESSION, ""), os.environ.get(HOST, "")
    if not tokens.ID.fullmatch(sid):
        raise UsageError(f"{SESSION} is not an id: run register in a Claude Code session")
    if host and not tokens.ID.fullmatch(host):
        raise UsageError(f"{HOST} is not an id")
    if not board.NAME.fullmatch(batch):
        raise UsageError("--batch must be a batch name: letters, digits, _, . and -")
    path = tokens.settings(cfg)["register_file"]
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        state.lock_fd(lock)  # held from the read to the rename: 2 registers never lose an entry
        rows = [r for r in registered(path) if r["id"] != sid] + [{"id": sid, "host": host, "batch": batch,
                                                                    "role": role}]
        # every value is checked against an id or name pattern above: no quote or backslash to escape
        text = "".join(f'[[session]]\nid = "{r["id"]}"\nhost = "{r["host"]}"\nbatch = "{r["batch"]}"\n'
                       f'role = "{r["role"]}"\n\n' for r in rows)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")  # mode 600 from the start
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    finally:
        os.close(lock)
    return f"TOKENS REGISTER: {sid} as {role} of {batch}"


def _lines(path: Path):
    """Each line of a transcript as a JSON object, or None for a line that is not one; an open or read error is an
    OSError (runcost._lines would end silently)."""
    with path.open("rb") as f:
        for raw in f:
            try:
                obj = json.loads(raw.decode("utf-8"))
            except ValueError:
                obj = None
            yield obj if isinstance(obj, dict) else None


def _readable(path: Path, bad: list[Path]):
    """The lines of _lines(path); an open or read error ends them and adds path to bad."""
    try:
        yield from _lines(path)
    except OSError:
        bad.append(path)


def _usage(u: dict) -> dict | None:
    """The 4 numbers and the cache-write split of a usage block, or None when a number is missing or bad."""
    values = {k: u.get(k) for k in tokens.USAGE}
    if not all(runcost._num(v) and v >= 0 for v in values.values()):
        return None
    cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
    cw5, cw1 = cc.get("ephemeral_5m_input_tokens"), cc.get("ephemeral_1h_input_tokens")
    if cw5 is None and cw1 is None:  # a legacy block: the total was the 5-minute TTL, as cost.py
        cw5, cw1 = values["cache_creation_input_tokens"], 0
    if not all(runcost._num(v) and v >= 0 for v in (cw5 or 0, cw1 or 0)):
        return None
    return {**values, "cw5": cw5 or 0, "cw1": cw1 or 0}


def records(entry: dict, prices: dict, bad: list[Path] | None = None) -> list[dict]:
    """The usage records of 1 registered session, or 1 record with no numbers. A transcript that cannot be opened or
    read goes to bad, with what it gave before the error; a session with no usage line and a bad transcript has no
    record: it is not known to have no usage."""
    bad = [] if bad is None else bad
    before = len(bad)
    sid = entry["id"]
    projects = Path.home() / ".claude" / "projects"
    files = sorted(projects.glob(f"*/{sid}.jsonl")) + sorted(projects.glob(f"*/{sid}/subagents/*.jsonl"))
    calls: dict[str, dict] = {}
    last = None
    for path in files:
        for n, d in enumerate(_readable(path, bad), 1):
            if not d:
                continue
            t = d.get("timestamp")
            good_t = isinstance(t, str) and t.endswith("Z") and pages._time(t) is not None
            if good_t:
                last = max(last or t, t)
            m = d.get("message")
            u = m.get("usage") if isinstance(m, dict) else None
            if not isinstance(u, dict):
                continue
            use, mid = _usage(u), m.get("id")
            if use is None or not good_t or not (isinstance(mid, str) and tokens.ID.fullmatch(mid)):
                print(f"session_usage: {path}:{n}: skipped: a bad usage, message id or timestamp", file=sys.stderr)
                continue
            s = d.get("sessionId")
            model = m.get("model") if pages._ascii(m.get("model"), 100) else "-"
            cur = calls.setdefault(mid, {"sessionId": s if isinstance(s, str) and tokens.ID.fullmatch(s) else sid,
                                         "timestamp": t, "id": mid, "model": model,
                                         **dict.fromkeys(use, 0)})
            for k, v in use.items():
                cur[k] = max(cur[k], v)
    base = {"batch": entry["batch"], "role": entry["role"]}
    if not calls and len(bad) > before:
        return []
    if not calls:
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return [{"sessionId": sid, "timestamp": last or now, "model": "-", **base}]
    out = []
    for c in calls.values():
        priced = cost.price_calls({c["id"]: {"model": c["model"], "chars": 0, "ts": c["timestamp"], "think": 0,
                                             "in": c["input_tokens"], "out": c["output_tokens"],
                                             "cr": c["cache_read_input_tokens"], "cw5": c["cw5"], "cw1": c["cw1"]}},
                                  prices)
        usd = {} if priced["unpriced"] else {"usd": round(priced["low"], 6)}  # an unpriced model: no data, never $0
        out.append({k: c[k] for k in ("sessionId", "timestamp", "id", "model", *tokens.USAGE)} | base | usd)
    return out


def push(cfg: dict) -> int:
    conf = cfg.get("pages") if isinstance(cfg.get("pages"), dict) else {}
    host, command = conf.get("wb_host", ""), conf.get("wb_command", "") or WB_COMMAND
    if not (pages._ascii(host, 80) and not host.startswith("-")):
        raise UsageError("pages.wb_host must name the host of wb for push")  # private: never the value
    if not pages._copy_text(command):
        raise UsageError(f"pages.wb_command must be empty or {pages.COPY_RULE}")
    rows = registered(tokens.settings(cfg)["register_file"])
    prices = cost.load_prices()
    bad: list[Path] = []
    recs = [r for e in rows for r in records(e, prices, bad)]
    for path in bad:
        print(f"SKIPPED {path} unreadable", file=sys.stderr)  # the path only
    recs = [r for r in recs if tokens.problem(r) is None]  # what import refuses never leaves the Mac
    data = "".join(json.dumps(r) + "\n" for r in recs).encode("utf-8")
    code = subprocess.run(["ssh", host, f"{command} tokens import"], input=data).returncode
    print(f"TOKENS PUSH: {len(recs):,} records of {len(rows):,} sessions, ssh exit {code}")
    return code or (1 if bad else 0)


def main(argv: list[str] | None = None, cfg: dict | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="mode", required=True)
    r = sub.add_parser("register", help="add the calling session to the register")
    r.add_argument("--batch", required=True)
    r.add_argument("--role", required=True, choices=tokens.SESSION_ROLES)
    sub.add_parser("push", help="send the usage records of the registered sessions to wb tokens import")
    args = ap.parse_args(argv)
    try:
        cfg = cfg if isinstance(cfg, dict) else config.load_workbench()
        if args.mode == "register":
            print(register(cfg, args.batch, args.role))
            return 0
        return push(cfg)
    except (UsageError, OSError, ValueError) as e:  # OSError and ValueError: a path at most, never a line
        print(f"session_usage: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
