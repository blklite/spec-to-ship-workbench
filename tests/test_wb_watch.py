"""`wb watch <id> [<id> ...] [--timeout SECONDS]` blocks on events.jsonl."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from wb import events, state
from wb.cli import main
from wb_fakes import make_cfg

ENDING_KINDS = ("wait", "ready", "step_failed", "stop", "merge", "closed_by_hand", "budget_alert")
IGNORED_KINDS = ("intake", "build", "builder_fallback", "snooze", "ack", "talk")


def _running_phase(cfg, st, items):
    return {"state": "running", "what": None, "who": None, "blockers": None, "since": None, "next": None}


def _make_item(cfg: dict, item_id: str, *, stage: str = "build", status: str = "running") -> dict:
    st = state.new(item_id)
    st.update(stage=stage, status=status, limits={"usd": 40.0, "hours": 2.0, "rounds": 2})
    state.save(cfg, st)
    return st


def _append_raw(log: Path, data: bytes) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as f:
        f.write(data)


def _event_bytes(kind: str, item) -> bytes:
    return (json.dumps({"v": 1, "time": "2026-11-27T12:00:00Z", "kind": kind, "item": item}) + "\n").encode("utf-8")


class FakeClock:
    """Deterministic monotonic clock + sleep with scripted actions at tick counts."""

    def __init__(self, actions: dict[int, list] | None = None):
        self.t = 0.0
        self.sleeps: list[float] = []
        self.actions = actions or {}

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        assert len(self.sleeps) < 50000, "watch loop did not terminate"
        self.sleeps.append(seconds)
        self.t += seconds
        tick = len(self.sleeps)
        for fn in self.actions.get(tick, []):
            fn()


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    _make_item(cfg, "A")
    _make_item(cfg, "B")
    log = state.home(cfg) / events.FILE
    return cfg, personas, log


def _wire_watch(monkeypatch, fake_clock: FakeClock, phase_fn=_running_phase):
    from wb import watch

    monkeypatch.setattr(watch, "clock", fake_clock.now)
    monkeypatch.setattr(watch, "sleep", fake_clock.sleep)
    monkeypatch.setattr(watch, "item_phase", phase_fn)


# AC 1: An event ends the wait

def test_a_ready_line_after_the_start_ends_the_wait(env, monkeypatch, capsys):
    cfg, personas, log = env
    _append_raw(log, _event_bytes("intake", "A"))
    fc = FakeClock({2: [lambda: _append_raw(log, _event_bytes("ready", "B"))]})
    _wire_watch(monkeypatch, fc)

    code = main(["watch", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0
    assert err == ""
    lines = out.splitlines()
    assert len(lines) == 1
    assert lines[0] == (
        "WATCH: B stage=build status=running state=running rounds=0/2 usd=0.0/40.0 hours=0.0/2.0 event=ready"
    )
    assert len(fc.sleeps) == 2


@pytest.mark.parametrize("kind", ENDING_KINDS)
def test_each_ending_kind_ends_the_wait(env, monkeypatch, capsys, kind):
    cfg, personas, log = env
    fc = FakeClock({1: [lambda: _append_raw(log, _event_bytes(kind, "B"))]})
    _wire_watch(monkeypatch, fc)

    code = main(["watch", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0
    assert err == ""
    assert out.strip().startswith("WATCH: B ")
    assert out.strip().endswith(f" event={kind}")


def test_build_intake_and_other_item_lines_do_not_end_it(env, monkeypatch, capsys):
    cfg, personas, log = env

    def write_ignored():
        for kind in IGNORED_KINDS:
            _append_raw(log, _event_bytes(kind, "A"))
        _append_raw(log, _event_bytes("ready", "C"))
        _append_raw(log, _event_bytes("wait", "C"))

    fc = FakeClock({1: [write_ignored]})
    _wire_watch(monkeypatch, fc)

    code = main(["watch", "A", "B", "--timeout", "5"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 3
    assert err == ""
    assert out == "WATCH: TIMEOUT A B\n"


def test_a_line_before_the_start_does_not_end_it(env, monkeypatch, capsys):
    cfg, personas, log = env
    _append_raw(log, _event_bytes("ready", "A"))
    _append_raw(log, _event_bytes("wait", "B"))
    fc = FakeClock()
    _wire_watch(monkeypatch, fc)

    code = main(["watch", "A", "B", "--timeout", "5"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 3
    assert err == ""
    assert out == "WATCH: TIMEOUT A B\n"


def test_first_ending_line_in_file_order_wins_and_int_item_matches(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    _make_item(cfg, "818")
    _make_item(cfg, "819")
    log = state.home(cfg) / events.FILE

    def write_two():
        _append_raw(log, _event_bytes("wait", 819) + _event_bytes("ready", 818))

    fc = FakeClock({1: [write_two]})
    _wire_watch(monkeypatch, fc)

    code = main(["watch", "818", "819", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0
    assert err == ""
    assert out.strip().startswith("WATCH: 819 ")
    assert out.strip().endswith(" event=wait")


def test_bad_json_and_malformed_lines_warn_once_each_and_continue(env, monkeypatch, capsys):
    cfg, personas, log = env

    def write_bad_then_good():
        _append_raw(
            log,
            b"{not json\n"
            b"[1, 2, 3]\n"
            b'{"item": "A"}\n'
            b'{"kind": "ready"}\n'
            + _event_bytes("ready", "A"),
        )

    fc = FakeClock({1: [write_bad_then_good]})
    _wire_watch(monkeypatch, fc)

    code = main(["watch", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0
    assert out.strip().startswith("WATCH: A ")
    assert out.strip().endswith(" event=ready")
    assert len(err.splitlines()) == 4


# AC 2: The state check ends the wait

def _phase_dict(name: str) -> dict:
    return {"state": name, "what": None, "who": None, "blockers": None, "since": None, "next": None}


def test_two_not_running_checks_end_with_event_none(env, monkeypatch, capsys):
    cfg, personas, _ = env
    fc = FakeClock()
    seen: list[tuple[str, float, Path]] = []

    def fake_phase(c, st, items):
        seen.append((st["id"], fc.now(), st.get("_folder")))
        return _phase_dict("gate pending" if st["id"] == "B" else "running")

    _wire_watch(monkeypatch, fc, fake_phase)

    code = main(["watch", "A", "B", "--timeout", "120"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0
    assert err == ""
    assert out == (
        "WATCH: B stage=build status=running state=gate-pending rounds=0/2 usd=0.0/40.0 hours=0.0/2.0 event=none\n"
    )
    assert fc.now() == 30.0
    b_checks = [(t, folder) for item_id, t, folder in seen if item_id == "B"]
    assert b_checks == [(0.0, state.item_dir(cfg, "B")), (30.0, state.item_dir(cfg, "B"))]


def test_one_not_running_check_alone_does_not_end_it(env, monkeypatch, capsys):
    cfg, personas, _ = env
    fc = FakeClock()
    calls = {"A": 0}

    def fake_phase(c, st, items):
        if st["id"] == "A":
            calls["A"] += 1
            return _phase_dict("queued" if calls["A"] == 1 else "running")
        return _phase_dict("running")

    _wire_watch(monkeypatch, fc, fake_phase)

    code = main(["watch", "A", "B", "--timeout", "60"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 3
    assert err == ""
    assert out == "WATCH: TIMEOUT A B\n"
    assert calls["A"] == 3  # t=0, t=30, t=60


def test_a_running_check_resets_the_not_running_streak(env, monkeypatch, capsys):
    cfg, personas, _ = env
    fc = FakeClock()
    states = iter(["queued", "running", "queued", "queued"])

    def fake_phase(c, st, items):
        if st["id"] == "A":
            return _phase_dict(next(states))
        return _phase_dict("running")

    _wire_watch(monkeypatch, fc, fake_phase)

    code = main(["watch", "A", "B", "--timeout", "120"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0
    assert err == ""
    assert out.strip().startswith("WATCH: A ")
    assert out.strip().endswith(" event=none")
    assert fc.now() == 90.0  # t=0 (1), t=30 (reset 0), t=60 (1), t=90 (2 -> end)


# AC 3: Partial lines, rotation, timeout and validation

def test_a_line_with_no_line_feed_waits_for_it(env, monkeypatch, capsys):
    cfg, personas, log = env
    part1 = b'{"v": 1, "kind": "ready", "item": "B", "text": "caf\xc3'  # split multibyte UTF-8, no \n
    part2 = b'\xa9"}\n'
    fc = FakeClock({
        1: [lambda: _append_raw(log, part1)],
        3: [lambda: _append_raw(log, part2)],
    })
    _wire_watch(monkeypatch, fc)

    code = main(["watch", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0
    assert err == ""  # partial line was not parsed prematurely as bad JSON
    assert out.strip().startswith("WATCH: B ")
    assert out.strip().endswith(" event=ready")
    assert fc.now() == 3.0


def test_complete_line_followed_by_partial_line_advances_only_to_last_lf(env, monkeypatch, capsys):
    cfg, personas, log = env
    ready_line = _event_bytes("ready", "A")
    fc = FakeClock({
        1: [lambda: _append_raw(log, _event_bytes("intake", "A") + ready_line[:-1])],
        3: [lambda: _append_raw(log, b"\n")],
    })
    _wire_watch(monkeypatch, fc)

    code = main(["watch", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0
    assert err == ""
    assert out.strip().startswith("WATCH: A ")
    assert out.strip().endswith(" event=ready")
    assert fc.now() == 3.0


def test_a_shorter_file_restarts_at_0(env, monkeypatch, capsys):
    cfg, personas, log = env
    _append_raw(log, _event_bytes("intake", "A") * 10)
    old_size = log.stat().st_size
    new_line = _event_bytes("ready", "B")
    assert len(new_line) < old_size

    def rotate():
        log.write_bytes(new_line)

    fc = FakeClock({2: [rotate]})
    _wire_watch(monkeypatch, fc)

    code = main(["watch", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0
    assert err == ""
    assert out.strip().startswith("WATCH: B ")
    assert out.strip().endswith(" event=ready")
    assert fc.now() == 2.0


def test_a_missing_file_is_empty(env, monkeypatch, capsys):
    cfg, personas, log = env
    assert not log.exists()
    fc = FakeClock({2: [lambda: _append_raw(log, _event_bytes("stop", "A"))]})
    _wire_watch(monkeypatch, fc)

    code = main(["watch", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0
    assert err == ""
    assert out.strip().startswith("WATCH: A ")
    assert out.strip().endswith(" event=stop")
    assert fc.now() == 2.0


def test_the_timeout_prints_and_exits_3(env, monkeypatch, capsys):
    cfg, personas, _ = env
    fc = FakeClock()
    _wire_watch(monkeypatch, fc)

    code = main(["watch", "A", "B", "--timeout", "5"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 3
    assert err == ""
    assert out == "WATCH: TIMEOUT A B\n"
    assert fc.now() == 5.0


def test_default_timeout_is_21600_seconds(env, monkeypatch, capsys):
    cfg, personas, _ = env
    fc = FakeClock()
    _wire_watch(monkeypatch, fc)

    code = main(["watch", "A"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 3
    assert err == ""
    assert out == "WATCH: TIMEOUT A\n"
    assert fc.now() == 21600.0


@pytest.mark.parametrize("bad_id", ["Z", "../bad"])
def test_an_unknown_id_exits_2_before_the_wait(env, monkeypatch, capsys, bad_id):
    cfg, personas, _ = env
    fc = FakeClock()
    phase_calls = 0

    def fail_if_called(c, st, items):
        nonlocal phase_calls
        phase_calls += 1
        return _running_phase(c, st, items)

    _wire_watch(monkeypatch, fc, fail_if_called)

    code = main(["watch", "A", bad_id], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 2
    assert out == ""
    assert err.startswith("wb: ")
    assert fc.sleeps == []
    assert phase_calls == 0


@pytest.mark.parametrize("bad_timeout", ["0", "-5", "abc", "nan", "inf"])
def test_invalid_timeout_exits_2_before_the_wait(env, monkeypatch, capsys, bad_timeout):
    cfg, personas, _ = env
    fc = FakeClock()
    phase_calls = 0

    def fail_if_called(c, st, items):
        nonlocal phase_calls
        phase_calls += 1
        return _running_phase(c, st, items)

    _wire_watch(monkeypatch, fc, fail_if_called)

    code = main(["watch", "A", "--timeout", bad_timeout], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 2
    assert out == ""
    assert err.startswith("wb: ")
    assert fc.sleeps == []
    assert phase_calls == 0


def test_duplicate_ids_are_deduped_and_watch_writes_nothing(env, monkeypatch, capsys):
    cfg, personas, _ = env
    home = state.home(cfg)
    before = sorted(p.relative_to(home).as_posix() for p in home.rglob("*"))
    fc = FakeClock()
    _wire_watch(monkeypatch, fc)

    code = main(["watch", "A", "B", "A", "--timeout", "3"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 3
    assert err == ""
    assert out == "WATCH: TIMEOUT A B\n"
    after = sorted(p.relative_to(home).as_posix() for p in home.rglob("*"))
    assert after == before


# AC 4: README

def test_the_readme_has_the_watch_row():
    from conftest import ROOT

    text = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    commands = text.split("\n## Commands\n", 1)[1].split("\n## ", 1)[0]
    assert "python -m wb watch <id> [<id> ...] [--timeout SECONDS]" in commands
    rows = [line for line in commands.splitlines() if line.startswith("| `watch` |")]
    assert len(rows) == 1
    row = rows[0]
    for kind in ENDING_KINDS:
        assert f"`{kind}`" in row, kind
    for need in (
        "30 seconds",
        "2 checks in a row",
        "WATCH:",
        "event=<kind>",
        "event=none",
        "WATCH: TIMEOUT",
        "exit 0",
        "exit 2",
        "exit 3",
    ):
        assert need in row, need





def test_a_line_written_during_the_id_checks_still_counts(env, monkeypatch, capsys):
    cfg, personas, log = env
    fc = FakeClock()
    _wire_watch(monkeypatch, fc)
    real_load = state.load
    written = []

    def load_and_write(c, item_id):
        if not written:
            written.append(item_id)
            _append_raw(log, _event_bytes("ready", "B"))
        return real_load(c, item_id)

    monkeypatch.setattr(state, "load", load_and_write)

    code = main(["watch", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas)
    out, _ = capsys.readouterr()
    assert code == 0
    assert out.startswith("WATCH: B ") and out.endswith(" event=ready\n")


# Rule 5: the real watch path never reads an item's spec, runs or env files

READ_OK = frozenset({"state.json", "run.lock", events.FILE})


def _item_with_spec_and_runs(cfg: dict, tmp_path: Path, item_id: str) -> None:
    """A running item with no live pid, a spec that names a Build after item and a run folder with counters."""
    spec = tmp_path / f"spec-{item_id}.md"
    spec.write_text("**Build after:** #C.\n", encoding="utf-8")
    run_folder = state.item_dir(cfg, item_id) / "runs" / "1"
    run_folder.mkdir(parents=True)
    (run_folder / "counters.json").write_text(json.dumps({"end": "2026-11-27T11:00:00Z"}), encoding="utf-8")
    st = state.load(cfg, item_id)
    st["spec"] = {"path": str(spec), "sha256": None}
    st["steps"] = [{"n": 1, "run_folder": str(run_folder)}]
    state.save(cfg, st)


def _guard_reads(monkeypatch, tmp_path: Path) -> list[str]:
    """Fail each open of a file under tmp_path whose name is not state.json, run.lock or events.jsonl."""
    import builtins
    import io

    real_open = io.open
    opened: list[str] = []

    def guarded(file, *args, **kwargs):
        if isinstance(file, (str, Path)) and Path(file).is_relative_to(tmp_path):
            opened.append(Path(file).name)
            if Path(file).name not in READ_OK:
                raise AssertionError(f"wb watch read a forbidden file: {file}")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", guarded)
    monkeypatch.setattr(builtins, "open", guarded)
    return opened


def test_the_state_check_reads_no_spec_and_no_runs(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    _make_item(cfg, "A")
    _make_item(cfg, "C")
    _item_with_spec_and_runs(cfg, tmp_path, "A")
    _item_with_spec_and_runs(cfg, tmp_path, "C")
    fc = FakeClock()
    from wb import watch

    monkeypatch.setattr(watch, "clock", fc.now)
    monkeypatch.setattr(watch, "sleep", fc.sleep)
    opened = _guard_reads(monkeypatch, tmp_path)

    code = main(["watch", "A", "--timeout", "120"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0
    assert err == ""
    assert out == (
        "WATCH: A stage=build status=running state=ready-to-build rounds=0/2 usd=0.0/40.0 hours=0.0/2.0 event=none\n"
    )
    assert "state.json" in opened


def test_the_event_exit_reads_no_spec_and_no_runs(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    _make_item(cfg, "A")
    _make_item(cfg, "B")
    _item_with_spec_and_runs(cfg, tmp_path, "B")
    log = state.home(cfg) / events.FILE
    fc = FakeClock({1: [lambda: _append_raw(log, _event_bytes("ready", "B"))]})
    from wb import watch

    monkeypatch.setattr(watch, "clock", fc.now)
    monkeypatch.setattr(watch, "sleep", fc.sleep)
    monkeypatch.setattr(watch, "STATE_SECONDS", 1000)  # only the event can end this wait
    _guard_reads(monkeypatch, tmp_path)

    code = main(["watch", "A", "B", "--timeout", "10"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 0
    assert err == ""
    assert out == (
        "WATCH: B stage=build status=running state=ready-to-build rounds=0/2 usd=0.0/40.0 hours=0.0/2.0 event=ready\n"
    )
