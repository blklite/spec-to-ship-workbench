"""`wb wait <id> [<id> ...] [--timeout SECONDS]` blocks until 1 item changes state."""

from __future__ import annotations

import builtins
import io
import json
import os
from pathlib import Path

import pytest

from wb import events, state
from wb.cli import main
from wb_fakes import make_cfg

ENDING_KINDS = ("wait", "ready", "step_failed", "stop", "merge", "closed_by_hand", "budget_alert")
IGNORED_KINDS = ("intake", "build", "step_start", "step_end", "snooze", "ack", "talk")
READ_OK = frozenset({"state.json", "run.lock", events.FILE})
MERGE_REC = {"merge": {"sha": "a" * 40, "time": "2026-12-02T12:00:00Z", "by": "main"}}
BY_HAND_REC = {"by_hand": {"note": "done", "time": "2026-12-02T12:00:00Z"}}


def _make_item(cfg: dict, item_id: str, *, stage: str = "build", status: str = "running", records: dict | None = None) -> dict:
    st = state.new(item_id)
    st.update(stage=stage, status=status, limits={"usd": 40.0, "hours": 2.0, "rounds": 2}, records=dict(records or {}))
    state.save(cfg, st)
    return st


def _append_raw(log: Path, data: bytes) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as f:
        f.write(data)


def _event_bytes(kind: str, item) -> bytes:
    return (json.dumps({"v": 1, "time": "2026-12-02T12:00:00Z", "kind": kind, "item": item}) + "\n").encode("utf-8")


def _update_item(cfg: dict, item_id: str, **changes) -> None:
    st = state.load(cfg, item_id)
    if "records" in changes:
        st["records"].update(changes.pop("records"))
    st.update(changes)
    state.save(cfg, st)


class FakeClock:
    def __init__(self, actions: dict[int, list] | None = None):
        self.t, self.sleeps, self.actions = 0.0, [], actions or {}

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        assert len(self.sleeps) < 50000, "wait loop did not terminate"
        self.sleeps.append(seconds)
        self.t += seconds
        for fn in self.actions.get(len(self.sleeps), []):
            fn()


def _wire_clock(monkeypatch, fc: FakeClock):
    from wb import watch
    monkeypatch.setattr(watch, "clock", fc.now)
    monkeypatch.setattr(watch, "sleep", fc.sleep)


@pytest.fixture
def env(tmp_path):
    cfg, personas = make_cfg(tmp_path)
    _make_item(cfg, "A")
    _make_item(cfg, "B")
    return cfg, personas, state.home(cfg) / events.FILE


# AC 1: A change ends the wait

@pytest.mark.parametrize("kind,exp_state,exp_stage,exp_status,exp_cause", [
    ("status", "waiting", "build", "waiting", "state"),
    ("stage", "queued", "review", "running", "state"),
    ("merge", "merged", "build", "running", "closed"),
    ("by_hand", "merged", "build", "running", "closed"),
    ("stop", "ready-to-build", "build", "running", "event:stop"),
])
def test_a_change_ends_the_wait(env, monkeypatch, capsys, kind, exp_state, exp_stage, exp_status, exp_cause):
    cfg, personas, log = env
    acts = {
        "status": lambda: _update_item(cfg, "A", status="waiting"),
        "stage": lambda: _update_item(cfg, "A", stage="review"),
        "merge": lambda: _update_item(cfg, "A", records=MERGE_REC),
        "by_hand": lambda: _update_item(cfg, "A", records=BY_HAND_REC),
        "stop": lambda: _append_raw(log, _event_bytes("stop", "A")),
    }
    fc = FakeClock({1: [acts[kind]]})
    _wire_clock(monkeypatch, fc)
    code = main(["wait", "A", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0 and err == "" and fc.sleeps == [2]
    assert out == (f"WAIT: A stage={exp_stage} status={exp_status} state={exp_state}"
                   f" rounds=0/2 usd=0.0/40.0 hours=0.0/2.0 was=build/running cause={exp_cause}\n")


@pytest.mark.parametrize("kind", ENDING_KINDS)
def test_each_ending_event_kind_ends_wait(env, monkeypatch, capsys, kind):
    cfg, personas, log = env
    _wire_clock(monkeypatch, FakeClock({1: [lambda: _append_raw(log, _event_bytes(kind, "B"))]}))
    code = main(["wait", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0 and err == "" and out.startswith("WAIT: B ") and out.endswith(f" was=build/running cause=event:{kind}\n")


def test_prior_and_ignored_events_do_not_end_wait(env, monkeypatch, capsys):
    cfg, personas, log = env
    _append_raw(log, _event_bytes("stop", "A") + _event_bytes("ready", "B"))
    _wire_clock(monkeypatch, FakeClock({1: [lambda: _append_raw(
        log, b"".join(_event_bytes(k, "A") for k in IGNORED_KINDS) + _event_bytes("stop", "C"))]}))
    code = main(["wait", "A", "B", "--timeout", "4"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 3 and err == "" and out == "WAIT: TIMEOUT A B after 4 s\n"


def test_event_written_during_id_checks_counts(env, monkeypatch, capsys):
    cfg, personas, log = env
    fc, real_load, written = FakeClock(), state.load, []
    _wire_clock(monkeypatch, fc)

    def load_and_write(c, item_id):
        if not written:
            written.append(item_id)
            _append_raw(log, _event_bytes("ready", "B"))
        return real_load(c, item_id)

    monkeypatch.setattr(state, "load", load_and_write)
    code = main(["wait", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0 and err == "" and fc.sleeps == []
    assert out.startswith("WAIT: B ") and out.endswith(" was=build/running cause=event:ready\n")


def test_partial_line_rotation_and_bad_line_in_events(env, monkeypatch, capsys):
    cfg, personas, log = env
    _append_raw(log, _event_bytes("intake", "A") * 10)
    part1 = b'{"v": 1, "kind": "stop", "item": "A"}\n'
    _wire_clock(monkeypatch, FakeClock({
        1: [lambda: log.write_bytes(b"{bad json\n" + part1[:-1])],
        2: [lambda: _append_raw(log, b"\n")],
    }))
    code = main(["wait", "A", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0 and out.startswith("WAIT: A ") and out.endswith(" was=build/running cause=event:stop\n")
    assert len(err.splitlines()) == 1


# AC 2: The time limit

def test_timeout_line_and_exit(env, monkeypatch, capsys):
    cfg, personas, _ = env
    fc = FakeClock()
    _wire_clock(monkeypatch, fc)
    code = main(["wait", "A", "B", "--timeout", "5"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 3 and err == "" and out == "WAIT: TIMEOUT A B after 5 s\n"
    assert fc.now() == 5.0 and fc.sleeps == [2, 2, 1]


def test_default_is_default_seconds(env, monkeypatch, capsys):
    cfg, personas, _ = env
    fc = FakeClock()
    _wire_clock(monkeypatch, fc)
    assert main(["wait", "A"], cfg=cfg, personas=personas) == 3
    assert capsys.readouterr() == ("WAIT: TIMEOUT A after 540 s\n", "") and fc.now() == 540.0

    cfg["wait"] = {"default_seconds": 7, "poll_seconds": 3}
    fc2 = FakeClock()
    _wire_clock(monkeypatch, fc2)
    assert main(["wait", "A"], cfg=cfg, personas=personas) == 3
    assert capsys.readouterr() == ("WAIT: TIMEOUT A after 7 s\n", "")
    assert fc2.now() == 7.0 and fc2.sleeps == [3, 3, 1]


# AC 3: Several ids

def test_change_of_b_among_a_b_c(env, monkeypatch, capsys):
    cfg, personas, _ = env
    _make_item(cfg, "C")
    _wire_clock(monkeypatch, FakeClock({1: [lambda: _update_item(cfg, "B", stage="review")]}))
    code = main(["wait", "A", "B", "C", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0 and err == "" and out.startswith("WAIT: B stage=review status=running ")
    assert out.endswith(" was=build/running cause=state\n")


def test_duplicate_id_waited_once(env, monkeypatch, capsys):
    cfg, personas, _ = env
    _wire_clock(monkeypatch, FakeClock())
    assert main(["wait", "A", "A", "B", "A", "--timeout", "5"], cfg=cfg, personas=personas) == 3
    assert capsys.readouterr() == ("WAIT: TIMEOUT A B after 5 s\n", "")


@pytest.mark.parametrize("record", [MERGE_REC, BY_HAND_REC])
def test_closed_at_start_ends_at_once(env, monkeypatch, capsys, record):
    cfg, personas, _ = env
    _make_item(cfg, "C", stage="delivery", status="ready", records=record)
    fc = FakeClock()
    _wire_clock(monkeypatch, fc)
    assert main(["wait", "A", "C", "--timeout", "10"], cfg=cfg, personas=personas) == 0
    out, err = capsys.readouterr()
    assert err == "" and fc.sleeps == []
    assert out == ("WAIT: C stage=delivery status=ready state=merged"
                   " rounds=0/2 usd=0.0/40.0 hours=0.0/2.0 was=delivery/ready cause=closed\n")


def test_closed_at_start_still_validates_all_ids_first(env, monkeypatch, capsys):
    cfg, personas, _ = env
    _make_item(cfg, "C", stage="delivery", status="ready", records=MERGE_REC)
    fc = FakeClock()
    _wire_clock(monkeypatch, fc)
    assert main(["wait", "C", "UNKNOWN", "--timeout", "10"], cfg=cfg, personas=personas) == 2
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("wb: no state of item UNKNOWN: ") and fc.sleeps == []


def test_event_beats_closed_and_state_and_ties_in_id_order(env, monkeypatch, capsys):
    cfg, personas, log = env
    # Event on B beats closed+state on A
    _wire_clock(monkeypatch, FakeClock({1: [lambda: (_update_item(cfg, "A", status="waiting", records=MERGE_REC),
                                                     _append_raw(log, _event_bytes("stop", "B")))]}))
    assert main(["wait", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas) == 0
    out, err = capsys.readouterr()
    assert err == "" and out.startswith("WAIT: B ") and out.endswith(" was=build/running cause=event:stop\n")

    # After the events, 1 pass in id order: a state change on A beats a closure on B
    _make_item(cfg, "A")
    _make_item(cfg, "B")
    _wire_clock(monkeypatch, FakeClock({1: [lambda: (_update_item(cfg, "A", status="waiting"),
                                                     _update_item(cfg, "B", status="waiting", records=MERGE_REC))]}))
    assert main(["wait", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas) == 0
    out, err = capsys.readouterr()
    assert err == "" and out.startswith("WAIT: A ") and out.endswith(" was=build/running cause=state\n")

    # On 1 item, closed is named before state
    _make_item(cfg, "A")
    _make_item(cfg, "B")
    _wire_clock(monkeypatch, FakeClock({1: [lambda: (_update_item(cfg, "A", status="waiting"),
                                                     _update_item(cfg, "B", status="waiting", records=MERGE_REC))]}))
    assert main(["wait", "B", "A", "--timeout", "10"], cfg=cfg, personas=personas) == 0
    out, err = capsys.readouterr()
    assert err == "" and out.startswith("WAIT: B ") and out.endswith(" was=build/running cause=closed\n")

    # Tie on events in same poll: B first in file, A first in given ids -> A wins
    _make_item(cfg, "A")
    _make_item(cfg, "B")
    _wire_clock(monkeypatch, FakeClock({1: [lambda: _append_raw(log, _event_bytes("stop", "B") + _event_bytes("ready", "A"))]}))
    assert main(["wait", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas) == 0
    out, err = capsys.readouterr()
    assert err == "" and out.startswith("WAIT: A ") and out.endswith(" was=build/running cause=event:ready\n")

    # Tie on state changes in same poll: given order B A -> B wins
    _make_item(cfg, "A")
    _make_item(cfg, "B")
    _wire_clock(monkeypatch, FakeClock({1: [lambda: (_update_item(cfg, "A", status="waiting"),
                                                     _update_item(cfg, "B", stage="review"))]}))
    assert main(["wait", "B", "A", "--timeout", "10"], cfg=cfg, personas=personas) == 0
    out, err = capsys.readouterr()
    assert err == "" and out.startswith("WAIT: B stage=review ") and out.endswith(" was=build/running cause=state\n")


# AC 4: CLI endings and read-only guarantees

@pytest.mark.parametrize("table,key,limit", [
    ({"max_seconds": 0}, "max_seconds", 86400), ({"max_seconds": 86401}, "max_seconds", 86400),
    ({"max_seconds": True}, "max_seconds", 86400), ({"max_seconds": False}, "max_seconds", 86400),
    ({"max_seconds": 1.5}, "max_seconds", 86400), ({"max_seconds": "10"}, "max_seconds", 86400),
    ({"max_seconds": None}, "max_seconds", 86400), ({"default_seconds": 0}, "default_seconds", 3600),
    ({"default_seconds": 3601}, "default_seconds", 3600), ({"default_seconds": True}, "default_seconds", 3600),
    ({"max_seconds": 100, "default_seconds": 101}, "default_seconds", 100),
    ({"mcp_max_seconds": 0}, "mcp_max_seconds", 3600), ({"mcp_max_seconds": 3601}, "mcp_max_seconds", 3600),
    ({"mcp_max_seconds": False}, "mcp_max_seconds", 3600),
    ({"max_seconds": 100, "mcp_max_seconds": 101}, "mcp_max_seconds", 100),
    ({"poll_seconds": 0}, "poll_seconds", 60), ({"poll_seconds": 61}, "poll_seconds", 60),
    ({"poll_seconds": True}, "poll_seconds", 60), ({"poll_seconds": "2"}, "poll_seconds", 60),
])
def test_bad_wait_config_key_exits_2_before_wait(env, monkeypatch, capsys, table, key, limit):
    cfg, personas, _ = env
    cfg["wait"] = table
    fc = FakeClock()
    _wire_clock(monkeypatch, fc)
    assert main(["wait", "A"], cfg=cfg, personas=personas) == 2 and fc.sleeps == []
    assert capsys.readouterr() == ("", f"wb: wait.{key} must be a whole number from 1 to {limit}\n")


def test_non_table_wait_config_exits_2(env, monkeypatch, capsys):
    cfg, personas, _ = env
    cfg["wait"] = "bad"
    fc = FakeClock()
    _wire_clock(monkeypatch, fc)
    assert main(["wait", "A"], cfg=cfg, personas=personas) == 2 and fc.sleeps == []
    assert capsys.readouterr() == ("", "wb: wait must be a table\n")


@pytest.mark.parametrize("bad,table,limit", [
    ("0", {}, 3600), ("-5", {}, 3600), ("5.0", {}, 3600), ("x", {}, 3600),
    ("", {}, 3600), ("3601", {}, 3600), ("9" * 5000, {}, 3600), ("101", {"max_seconds": 100}, 100),
])
def test_bad_timeout_exits_2_before_wait(env, monkeypatch, capsys, bad, table, limit):
    cfg, personas, _ = env
    if table:
        cfg["wait"] = table
    fc = FakeClock()
    _wire_clock(monkeypatch, fc)
    assert main(["wait", "A", "--timeout", bad], cfg=cfg, personas=personas) == 2 and fc.sleeps == []
    assert capsys.readouterr() == ("", f"wb: wait: --timeout must be a whole number from 1 to {limit}\n")


@pytest.mark.parametrize("bad_id,prefix", [("Z", "wb: no state of item Z: "), ("../bad", "wb: bad item id '../bad': ")])
def test_unknown_or_bad_id_exits_2_before_wait(env, monkeypatch, capsys, bad_id, prefix):
    cfg, personas, _ = env
    fc = FakeClock()
    _wire_clock(monkeypatch, fc)
    assert main(["wait", "A", bad_id, "--timeout", "10"], cfg=cfg, personas=personas) == 2 and fc.sleeps == []
    out, err = capsys.readouterr()
    assert out == "" and err.startswith(prefix)


@pytest.mark.parametrize("mode,prefix", [
    ("missing", "wb: no state of item A: "), ("corrupt", "wb: cannot read state of item A "),
])
def test_state_missing_or_unreadable_during_wait_exits_2(env, monkeypatch, capsys, mode, prefix):
    cfg, personas, _ = env
    path = state.item_dir(cfg, "A") / "state.json"
    act = path.unlink if mode == "missing" else (lambda: path.write_text("{not json", encoding="utf-8"))
    _wire_clock(monkeypatch, FakeClock({1: [act]}))
    assert main(["wait", "A", "--timeout", "10"], cfg=cfg, personas=personas) == 2
    out, err = capsys.readouterr()
    assert out == "" and err.startswith(prefix)


def test_a_missing_state_beats_an_event_in_the_same_poll(env, monkeypatch, capsys):
    cfg, personas, log = env
    gone = state.item_dir(cfg, "B") / "state.json"
    _wire_clock(monkeypatch, FakeClock({1: [lambda: (_append_raw(log, _event_bytes("stop", "A")), gone.unlink())]}))
    assert main(["wait", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas) == 2
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("wb: no state of item B: ")


@pytest.mark.parametrize("argv,need", [
    (["wait"], "the following arguments are required: id"),
    (["wait", "A", "--timeout"], "argument --timeout: expected one argument"),
])
def test_missing_id_or_timeout_value_is_argparse_error(env, capsys, argv, need):
    cfg, personas, _ = env
    with pytest.raises(SystemExit) as exc:
        main(argv, cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert exc.value.code == 2 and out == "" and need in err


def test_wait_writes_nothing_takes_no_lock_and_leaves_active_unchanged(env, monkeypatch, capsys):
    cfg, personas, _ = env
    owner_path = state.item_dir(cfg, "A") / "owner.json"
    old_owner = json.dumps({"batch": "b1", "session": "s1", "limit": 2, "active": "2026-11-28T06:00:00Z"})
    owner_path.write_text(old_owner, encoding="utf-8")
    os.utime(owner_path, (1700000000, 1700000000))
    old_mtime = owner_path.stat().st_mtime_ns
    home = state.home(cfg)
    before = sorted(p.relative_to(home).as_posix() for p in home.rglob("*"))
    _wire_clock(monkeypatch, FakeClock())
    assert main(["wait", "A", "--timeout", "4"], cfg=cfg, personas=personas) == 3
    capsys.readouterr()
    assert sorted(p.relative_to(home).as_posix() for p in home.rglob("*")) == before
    assert owner_path.read_text(encoding="utf-8") == old_owner and owner_path.stat().st_mtime_ns == old_mtime


def test_wait_reads_no_spec_and_no_runs(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    _make_item(cfg, "A")
    _make_item(cfg, "C")
    spec = tmp_path / "spec-A.md"
    spec.write_text("**Build after:** #C.\n", encoding="utf-8")
    run_folder = state.item_dir(cfg, "A") / "runs" / "1"
    run_folder.mkdir(parents=True)
    (run_folder / "counters.json").write_text(json.dumps({"end": "2026-12-02T11:00:00Z"}), encoding="utf-8")
    _update_item(cfg, "A", spec={"path": str(spec), "sha256": None}, steps=[{"n": 1, "run_folder": str(run_folder)}])
    real_open, opened = io.open, []

    def guarded(file, *args, **kwargs):
        if isinstance(file, (str, Path)) and Path(file).is_relative_to(tmp_path):
            opened.append(Path(file).name)
            if Path(file).name not in READ_OK:
                raise AssertionError(f"wb wait read a forbidden file: {file}")
        return real_open(file, *args, **kwargs)

    # The item stays running: its phase reads the spec and the run counters unless wait masks them
    _wire_clock(monkeypatch, FakeClock({1: [lambda: _update_item(cfg, "A", stage="review")]}))
    monkeypatch.setattr(io, "open", guarded)
    monkeypatch.setattr(builtins, "open", guarded)
    assert main(["wait", "A", "--timeout", "10"], cfg=cfg, personas=personas) == 0
    out, err = capsys.readouterr()
    assert err == "" and "state.json" in opened and out.startswith("WAIT: A stage=review status=running ")
    assert out.endswith(" was=build/running cause=state\n")
