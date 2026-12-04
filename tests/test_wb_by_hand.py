"""`wb record <id> by-hand --note <text>` closes an item that the main session did by hand."""

from __future__ import annotations

import hashlib
import json
import os

import pytest

from wb import cli, events, run, state
from wb.cli import main
from wb_fakes import make_cfg

STOP = "The build stopped: BUILD: BLOCKED - record only"
MERGE = {"sha": "0123456789abcdef0123456789abcdef01234567", "time": "2026-11-01T00:00:00Z", "by": "main"}


@pytest.fixture
def cfg(tmp_path):
    """A BLOCKED build with a merge record, a queued hold and a pr record."""
    cfg, _ = make_cfg(tmp_path)
    st = state.new("754")
    st.update(stage="build", status="waiting", tier="Medium", limits={"usd": 100.0, "hours": 4.0, "rounds": 2},
              question={"case": 2, "text": STOP, "run_folder": None, "queued": {"reason": "r", "after": None}})
    st["records"] = {"merge": MERGE, "pr": {"number": 5, "time": "2026-11-01T00:00:00Z"}}
    state.save(cfg, st)
    return cfg


def by_hand(cfg, *args, item_id="754") -> int:
    try:
        return main(["record", item_id, "by-hand", *args], cfg=cfg, personas={"roles": {}})
    except SystemExit as e:
        return e.code


def sbytes(cfg) -> bytes:
    return (state.item_dir(cfg, "754") / "state.json").read_bytes()


def ebytes(cfg) -> bytes:
    path = state.home(cfg) / events.FILE
    return path.read_bytes() if path.exists() else b""


def lines(cfg) -> list[dict]:
    return [json.loads(x) for x in ebytes(cfg).splitlines()]


def refused(cfg, capsys, *, code=2) -> None:
    before, ev = sbytes(cfg), ebytes(cfg)
    assert by_hand(cfg, "--note", "x") == code
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1 and out[0].startswith("WB: RECORD REFUSE 754 - "), out
    assert sbytes(cfg) == before and ebytes(cfg) == ev


# AC 1


def test_by_hand_closes_a_blocked_build(cfg, capsys):
    assert by_hand(cfg, "--note", "  done   by\thand ") == 0
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD OK 754 by-hand"]
    st = state.load(cfg, "754")
    assert (st["stage"], st["status"], st["question"]) == ("delivery", "ready", None)
    assert st["records"]["merge"] == MERGE and st["records"]["pr"]["number"] == 5
    assert st["records"]["by_hand"]["note"] == "done by hand"
    ev = lines(cfg)
    assert [(e["kind"], e["item"], e.get("note")) for e in ev] == [("closed_by_hand", "754", "done by hand"),
                                                                    ("wait_end", "754", None)]  # 
    assert ev[1]["how"] == "close"


@pytest.mark.parametrize("note", ["", "   ", "x" * 201])
def test_a_note_outside_1_to_200_is_a_usage_error(cfg, capsys, note):
    before = sbytes(cfg)
    assert by_hand(cfg, "--note", note) == 2
    assert "wb: record by-hand" in capsys.readouterr().err
    assert sbytes(cfg) == before and ebytes(cfg) == b""
    assert by_hand(cfg, "--note", "x" * 200) == 0


# AC 2


def test_refuses_with_no_merge_record(cfg, capsys):
    st = state.load(cfg, "754")
    del st["records"]["merge"]
    state.save(cfg, st)
    refused(cfg, capsys)


def test_refuses_a_running_item(cfg, capsys):
    run.lock_path(cfg, "754").write_text(json.dumps({"pid": os.getpid(), "token": run.start_token(os.getpid())}),
                                         encoding="utf-8")
    refused(cfg, capsys)


@pytest.mark.parametrize("approvals", [[], [{"kind": "high", "void": True}], [{"kind": "merge"}]])
def test_refuses_a_high_item_with_no_approval(cfg, capsys, approvals):
    st = state.load(cfg, "754")
    st.update(tier="High", approvals=approvals)
    state.save(cfg, st)
    refused(cfg, capsys)


def test_a_high_item_with_an_approval_closes(cfg):
    st = state.load(cfg, "754")
    st.update(tier="High", approvals=[{"kind": "high"}])
    state.save(cfg, st)
    assert by_hand(cfg, "--note", "x") == 0


def spec_bound(cfg, tmp_path):
    """A High item with a stored spec file and a high approval as machine.approve writes it."""
    spec = tmp_path / "spec-754.md"
    spec.write_bytes(b"# the spec\n")
    st = state.load(cfg, "754")
    st["spec"] = {"path": str(spec), "sha256": hashlib.sha256(b"# the spec\n").hexdigest()}
    st.update(tier="High", approvals=[{"kind": "high", "spec_sha256": st["spec"]["sha256"], "spec_bytes": 11,
                                       "url": st["work"]["url"], "time": "2026-11-01T00:00:00Z"}])
    state.save(cfg, st)
    return spec


@pytest.mark.parametrize("text", [b"# another spec\n", b"# the spec\nan appended line\n"])
def test_by_hand_refuses_a_high_item_whose_spec_changed_after_intake(cfg, capsys, tmp_path, text):
    spec_bound(cfg, tmp_path).write_bytes(text)  # an edit, or only an append with no new intake
    before, ev = sbytes(cfg), ebytes(cfg)
    assert by_hand(cfg, "--note", "x") == 2
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD REFUSE 754 - item 754 is High tier with no high approval"]
    assert sbytes(cfg) == before and ebytes(cfg) == ev


def test_by_hand_closes_a_high_item_with_the_spec_unchanged(cfg, capsys, tmp_path):
    spec_bound(cfg, tmp_path)
    assert by_hand(cfg, "--note", "x") == 0
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD OK 754 by-hand"]


# AC 5


def test_by_hand_twice_is_a_noop(cfg, capsys):
    assert by_hand(cfg, "--note", "first") == 0
    before, ev = sbytes(cfg), ebytes(cfg)
    run.lock_path(cfg, "754").write_text(json.dumps({"pid": os.getpid(), "token": run.start_token(os.getpid())}),
                                         encoding="utf-8")  # checked before the refusals
    assert by_hand(cfg, "--note", "second") == 0
    assert sbytes(cfg) == before and ebytes(cfg) == ev
    assert state.load(cfg, "754")["records"]["by_hand"]["note"] == "first"


# AC 3


def test_deliver_refuses_a_by_hand_item(cfg, capsys, monkeypatch):
    spawned = []
    monkeypatch.setattr(run, "spawn", lambda *a, **k: spawned.append(a))
    assert by_hand(cfg, "--note", "x") == 0
    capsys.readouterr()
    for extra in ([], ["--foreground"]):
        assert main(["deliver", "754", *extra], cfg=cfg, personas={"roles": {}}) == 2
        out = capsys.readouterr().out.splitlines()
        assert len(out) == 1 and out[0].startswith("WB: DELIVER REFUSE 754 - "), out
    assert spawned == []


def test_run_next_on_a_by_hand_item_starts_nothing(cfg, capsys, monkeypatch):
    monkeypatch.setattr(run, "spawn", lambda *a, **k: pytest.fail("a step started"))
    assert by_hand(cfg, "--note", "x") == 0
    before = sbytes(cfg)
    assert main(["run-next", "754"], cfg=cfg, personas={"roles": {}}) == 0
    assert "READY" in capsys.readouterr().out
    assert sbytes(cfg) == before
