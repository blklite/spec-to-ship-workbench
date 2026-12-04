"""cost/session_usage.py reads only the registered transcripts and sends only numbers.

The transcripts are fakes (tests/fixtures/tokens/projects/) that carry the canary in message.content, a tool
result and a summary line. HOME is a temporary folder, the prices are the fake ones of tests/fixtures/cost/, and
ssh is a stub on PATH that saves its argv and stdin: no test calls a real host.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import sys
import threading
from pathlib import Path

import pytest

from conftest import ROOT
from wb_fakes import make_cfg

sys.path.insert(0, str(ROOT / "cost"))
import session_usage  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "tokens" / "projects"
CANARY = "canary-" + "t-4410"
SSH = """#!/bin/sh
printf '%s\\n' "$@" > "$(dirname "$0")/argv.txt"
cat > "$(dirname "$0")/stdin.txt"
"""
BASE = {"model": "test-model-a", "batch": "b1", "role": "main", "sessionId": "sess-reg-1"}
EXPECTED = [
    # msg_t1: 2 streamed lines, the largest of each (the first): 1000 in + 300 out x 10 + 2000 read x 0.1 + 400 5-minute writes x 1.25
    {**BASE, "timestamp": "2026-11-24T10:00:05.000Z", "id": "msg_t1", "input_tokens": 1000, "output_tokens": 300,
     "cache_read_input_tokens": 2000, "cache_creation_input_tokens": 400, "usd": 0.0047},
    # msg_t2: a legacy block, its writes priced as 5-minute writes: 10 + 20 x 10 + 100 x 1.25
    {**BASE, "timestamp": "2026-11-24T10:01:00.000Z", "id": "msg_t2", "input_tokens": 10, "output_tokens": 20,
     "cache_read_input_tokens": 0, "cache_creation_input_tokens": 100, "usd": 0.000335},
    # msg_s1 of the subagent, a dated model id: 2000 + 50 x 10
    {**BASE, "model": "test-model-a-20260101", "timestamp": "2026-11-24T10:02:30.000Z", "id": "msg_s1",
     "input_tokens": 2000, "output_tokens": 50, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
     "usd": 0.0025},
    # a session with no usage line: 1 record with no numbers, at its last time
    {"sessionId": "sess-empty", "timestamp": "2026-11-25T08:00:00.000Z", "model": "-", "batch": "b2",
     "role": "runner"},
]


@pytest.fixture
def mac(tmp_path, monkeypatch):
    """(cfg, the stub folder, the paths read) with the fake transcripts in HOME and 2 sessions registered."""
    home = tmp_path / "home"
    shutil.copytree(FIX, home / ".claude" / "projects")
    monkeypatch.setenv("HOME", str(home))
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "ssh").write_text(SSH, encoding="utf-8")
    (stub / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub}:{session_usage.os.environ['PATH']}")
    cfg, _ = make_cfg(tmp_path)
    cfg["tokens"] = {"register_file": "~/.config/workbench/token-sessions.toml"}
    cfg["pages"]["wb_host"] = "wb-host"
    prices = session_usage.cost.load_prices(ROOT / "tests" / "fixtures" / "cost" / "prices.json")
    monkeypatch.setattr(session_usage.cost, "load_prices", lambda: prices)
    for sid, host, batch, role in (("sess-reg-1", "local_a1", "b1", "main"), ("sess-empty", "", "b2", "runner")):
        monkeypatch.setenv(session_usage.SESSION, sid)
        monkeypatch.setenv(session_usage.HOST, host)
        assert session_usage.main(["register", "--batch", batch, "--role", role], cfg=cfg) == 0
    read = []
    lines = session_usage._lines  # the transcript reader of push

    def spy(path):
        read.append(path.name)
        return lines(path)

    monkeypatch.setattr(session_usage, "_lines", spy)
    return cfg, stub, read


def test_push_sends_only_the_numbers_of_the_registered_sessions(mac, capfd):
    cfg, stub, read = mac
    assert session_usage.main(["push"], cfg=cfg) == 0
    out, err = capfd.readouterr()
    sent = (stub / "stdin.txt").read_text(encoding="utf-8")
    assert [json.loads(x) for x in sent.splitlines()] == EXPECTED
    assert (stub / "argv.txt").read_text(encoding="utf-8").splitlines() == ["wb-host", "python -m wb tokens import"]
    assert out == "TOKENS PUSH: 4 records of 2 sessions, ssh exit 0\n" and err == ""
    for text in (sent, out, err):
        assert CANARY not in text
    assert sorted(read) == ["agent-x1.jsonl", "sess-empty.jsonl", "sess-reg-1.jsonl"]  # never sess-unreg.jsonl


def test_a_bad_usage_line_names_its_path_and_line_only(mac, capfd, tmp_path):
    cfg, stub, _ = mac
    main = tmp_path / "home" / ".claude" / "projects" / "proj-a" / "sess-reg-1.jsonl"
    bad = {"type": "assistant", "sessionId": "sess-reg-1", "timestamp": "2026-11-24T10:03:00Z",
           "message": {"id": "msg_bad", "model": "test-model-a", "content": CANARY,
                       "usage": {"input_tokens": CANARY, "output_tokens": 1, "cache_read_input_tokens": 0,
                                 "cache_creation_input_tokens": 0}}}
    with main.open("a", encoding="utf-8") as f:
        f.write(json.dumps(bad) + "\n")
    assert session_usage.main(["push"], cfg=cfg) == 0
    out, err = capfd.readouterr()
    assert err == f"session_usage: {main}:7: skipped: a bad usage, message id or timestamp\n"
    assert CANARY not in (stub / "stdin.txt").read_text(encoding="utf-8") + out + err


def test_register_keeps_1_entry_per_session(mac, tmp_path, monkeypatch):
    cfg, _, _ = mac
    monkeypatch.setenv(session_usage.SESSION, "sess-reg-1")
    monkeypatch.setenv(session_usage.HOST, "local_a1")
    assert session_usage.main(["register", "--batch", "b3", "--role", "batch"], cfg=cfg) == 0
    path = tmp_path / "home" / ".config" / "workbench" / "token-sessions.toml"
    assert session_usage.registered(path) == [
        {"id": "sess-empty", "host": "", "batch": "b2", "role": "runner"},
        {"id": "sess-reg-1", "host": "local_a1", "batch": "b3", "role": "batch"}]
    assert path.stat().st_mode & 0o777 == 0o600


def test_register_waits_for_the_lock_and_writes_a_private_temp_file(mac, tmp_path, monkeypatch):
    """Rework 1: a register holds the lock beside the register from its read to its rename, and its temp file is
    mode 600 from the start (mkstemp, a unique name)."""
    cfg, _, _ = mac
    path = tmp_path / "home" / ".config" / "workbench" / "token-sessions.toml"
    before = path.read_text(encoding="utf-8")
    temps = []
    replace = session_usage.os.replace

    def spy(src, dst):
        temps.append((Path(src).parent, Path(src).name, os.stat(src).st_mode & 0o777))
        return replace(src, dst)

    monkeypatch.setattr(session_usage.os, "replace", spy)
    monkeypatch.setenv(session_usage.SESSION, "sess-new")
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # another register holds the lock
    codes = []
    t = threading.Thread(target=lambda: codes.append(
        session_usage.main(["register", "--batch", "b4", "--role", "main"], cfg=cfg)))
    t.start()
    t.join(0.5)
    assert t.is_alive() and path.read_text(encoding="utf-8") == before  # it waits: no read, no write
    path.write_text(before + '[[session]]\nid = "sess-other"\nhost = ""\nbatch = "b5"\nrole = "batch"\n\n',
                    encoding="utf-8")  # what the holder of the lock writes
    os.close(fd)
    t.join(10)
    assert codes == [0]
    assert [r["id"] for r in session_usage.registered(path)] == ["sess-reg-1", "sess-empty", "sess-other", "sess-new"]
    assert len(temps) == 1 and temps[0][0] == path.parent and temps[0][1] != path.name + ".tmp" \
        and temps[0][2] == 0o600


def test_an_unreadable_transcript_is_skipped_by_path_and_exits_1(mac, capfd, tmp_path):
    """Rework 1: a transcript that cannot be read is named on stderr, the other records go, and the exit is 1."""
    cfg, stub, _ = mac
    broken = tmp_path / "home" / ".claude" / "projects" / "proj-a" / "sess-reg-1" / "subagents" / "agent-z.jsonl"
    broken.mkdir()  # a folder: its open is an OSError
    empty = tmp_path / "home" / ".claude" / "projects" / "proj-a" / "sess-empty.jsonl"
    empty.unlink()
    empty.mkdir()  # the only transcript of sess-empty: no record of it, never a no-data one
    assert session_usage.main(["push"], cfg=cfg) == 1
    out, err = capfd.readouterr()
    assert err == f"SKIPPED {broken} unreadable\nSKIPPED {empty} unreadable\n"  # in the order of the register
    assert [json.loads(x) for x in (stub / "stdin.txt").read_text(encoding="utf-8").splitlines()] == EXPECTED[:3]
    assert out == "TOKENS PUSH: 3 records of 2 sessions, ssh exit 0\n"


def test_an_unpriced_model_has_no_usd(mac, capfd, tmp_path):
    """Rework 1 (a reviewer Low): a model that prices.json does not have gives no usd, so no data, never $0."""
    cfg, stub, _ = mac
    main = tmp_path / "home" / ".claude" / "projects" / "proj-a" / "sess-reg-1.jsonl"
    line = {"type": "assistant", "sessionId": "sess-reg-1", "timestamp": "2026-11-24T10:04:00Z",
            "message": {"id": "msg_u", "model": "test-model-unpriced", "content": CANARY,
                        "usage": {"input_tokens": 5, "output_tokens": 6, "cache_read_input_tokens": 0,
                                  "cache_creation_input_tokens": 0}}}
    with main.open("a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")
    assert session_usage.main(["push"], cfg=cfg) == 0
    sent = [json.loads(x) for x in (stub / "stdin.txt").read_text(encoding="utf-8").splitlines()]
    assert {**BASE, "model": "test-model-unpriced", "timestamp": "2026-11-24T10:04:00Z", "id": "msg_u",
            "input_tokens": 5, "output_tokens": 6, "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0} in sent  # no usd key


@pytest.mark.parametrize("sid", ["", "../x", "a*b"])
def test_register_needs_a_session_id(mac, capsys, monkeypatch, sid):
    cfg, _, _ = mac
    monkeypatch.setenv(session_usage.SESSION, sid)
    assert session_usage.main(["register", "--batch", "b1", "--role", "main"], cfg=cfg) == 2
    assert "CLAUDE_CODE_SESSION_ID is not an id" in capsys.readouterr().err


@pytest.mark.parametrize("host", ["", "-oProxyCommand=x"])
def test_push_needs_a_wb_host(mac, capsys, host):
    cfg, stub, _ = mac
    cfg["pages"]["wb_host"] = host
    assert session_usage.main(["push"], cfg=cfg) == 2
    assert capsys.readouterr().err == "session_usage: pages.wb_host must name the host of wb for push\n"
    assert not (stub / "stdin.txt").exists()


def test_push_counts_have_separators(mac, capfd, tmp_path):
    """TOKENS PUSH formats record and session counts with thousands separators."""
    cfg, _, _ = mac
    path = tmp_path / "home" / ".config" / "workbench" / "token-sessions.toml"
    path.write_text("".join(
        f'[[session]]\nid = "sess-bulk-{n}"\nhost = ""\nbatch = "b1"\nrole = "batch"\n\n' for n in range(1000)),
        encoding="utf-8")
    assert session_usage.main(["push"], cfg=cfg) == 0
    out, err = capfd.readouterr()
    assert out == "TOKENS PUSH: 1,000 records of 1,000 sessions, ssh exit 0\n" and err == ""
