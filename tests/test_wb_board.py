"""owner of each item, claim, release, wb board and the purge."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from wb import intake, state
from wb.cli import main
from wb_fakes import SPEC, make_cfg

T0 = dt.datetime(2026, 11, 28, 12, 0, 0, tzinfo=dt.timezone.utc)
T0_STR = "2026-11-28T12:00:00Z"


def run_cli(cfg, personas, *argv) -> int:
    """Run wb.cli.main; argparse exits with SystemExit."""
    try:
        return main(list(argv), cfg=cfg, personas=personas)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 2


def owner_path(cfg: dict, item_id: str) -> Path:
    return state.item_dir(cfg, item_id) / "owner.json"


def read_owner_raw(cfg: dict, item_id: str) -> dict:
    return json.loads(owner_path(cfg, item_id).read_text(encoding="utf-8"))


# AC 1: Owner at intake


def test_intake_with_owner_writes_owner_json_after_ok(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    code = run_cli(cfg, personas, "intake", str(SPEC), "--id", "7",
                   "--owner", "b1", "--session", "s.1", "--run-limit", "3")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert out.splitlines() == ["NOTE: no ruling check is configured", "WB: INTAKE OK 7"]
    assert read_owner_raw(cfg, "7") == {"batch": "b1", "session": "s.1", "limit": 3, "active": T0_STR}
    assert (state.item_dir(cfg, "7") / "owner.flock").is_file()
    assert "owner" not in state.load(cfg, "7")


def test_intake_without_owner_writes_no_owner_file(tmp_path, capsys):
    cfg, personas = make_cfg(tmp_path)
    assert run_cli(cfg, personas, "intake", str(SPEC), "--id", "7") == 0
    capsys.readouterr()
    assert not owner_path(cfg, "7").exists()
    assert not (state.item_dir(cfg, "7") / "owner.flock").exists()


@pytest.mark.parametrize("extra", [
    ["--owner", "b1"],
    ["--session", "s1"],
    ["--run-limit", "3"],
    ["--owner", "b1", "--run-limit", "3"],
    ["--session", "s1", "--run-limit", "3"],
    ["--owner", "-x", "--session", "s1"],
    ["--owner=-x", "--session", "s1"],
    ["--owner", "b1", "--session=-x"],
    ["--owner", "a" * 65, "--session", "s1"],
    ["--owner", "b1", "--session", "s" * 65],
    ["--owner", "bad/name", "--session", "s1"],
    ["--owner", "b1", "--session", "bad space"],
    ["--owner", "", "--session", "s1"],
    ["--owner", "b1", "--session", ""],
    ["--owner", "b1", "--session", "s1", "--run-limit", "0"],
    ["--owner", "b1", "--session", "s1", "--run-limit", "100"],
    ["--owner", "b1", "--session", "s1", "--run-limit", "1.5"],
    ["--owner", "b1", "--session", "s1", "--run-limit", "07"],
    ["--owner", "b1", "--session", "s1", "--run-limit", "-1"],
])
def test_intake_owner_bad_flags_exit_2_before_any_check_or_write(tmp_path, monkeypatch, capsys, extra):
    cfg, personas = make_cfg(tmp_path)
    st = state.new("7")
    st["status"] = "waiting"
    state.save(cfg, st)
    old_owner = {"batch": "b0", "session": "s0", "limit": 2, "active": "2026-11-28T01:00:00Z"}
    state.write_json(owner_path(cfg, "7"), old_owner)
    called = []
    monkeypatch.setattr(intake, "intake", lambda *a, **k: (called.append(1), [])[1])
    code = run_cli(cfg, personas, "intake", str(SPEC), "--id", "7", *extra)
    out, err = capsys.readouterr()
    assert code == 2 and out == "" and err != "" and "unrecognized arguments" not in err
    assert called == []
    assert read_owner_raw(cfg, "7") == old_owner


def test_intake_refused_sets_no_new_owner(tmp_path, capsys):
    cfg, personas = make_cfg(tmp_path)
    bad_spec = tmp_path / "bad.md"
    bad_spec.write_text("# Broken\n", encoding="utf-8")
    code = run_cli(cfg, personas, "intake", str(bad_spec), "--id", "7", "--owner", "b1", "--session", "s1")
    out, _ = capsys.readouterr()
    assert code == 1 and "WB: INTAKE REFUSE 7" in out
    assert not owner_path(cfg, "7").exists()

    # Existing item with owner: refused intake does not change batch/session/limit
    assert run_cli(cfg, personas, "intake", str(SPEC), "--id", "8",
                   "--owner", "b1", "--session", "s1", "--run-limit", "4") == 0
    capsys.readouterr()
    code = run_cli(cfg, personas, "intake", str(SPEC), "--id", "8",
                   "--owner", "b2", "--session", "s2", "--run-limit", "9")
    assert code == 1  # running item refuses new intake
    cur = read_owner_raw(cfg, "8")
    assert (cur["batch"], cur["session"], cur["limit"]) == ("b1", "s1", 4)


def test_intake_owner_write_failure_warns_and_exits_0(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    real_write = state.write_json

    def fail_owner(path, data):
        if Path(path).name == "owner.json":
            raise PermissionError("disk full")
        return real_write(path, data)

    monkeypatch.setattr(state, "write_json", fail_owner)
    code = run_cli(cfg, personas, "intake", str(SPEC), "--id", "7", "--owner", "b1", "--session", "s1")
    out, err = capsys.readouterr()
    assert code == 0
    assert out.splitlines()[-1] == "WB: INTAKE OK 7"
    assert "wb: the owner time of item 7 was not written: disk full" in err


def test_intake_no_run_limit_keeps_same_batch_limit_else_null(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    assert run_cli(cfg, personas, "intake", str(SPEC), "--id", "7",
                   "--owner", "b1", "--session", "s1", "--run-limit", "5") == 0
    capsys.readouterr()
    assert read_owner_raw(cfg, "7")["limit"] == 5

    # Amend same batch with no --run-limit -> limit stays 5
    st = state.load(cfg, "7")
    st["status"] = "waiting"
    state.save(cfg, st)
    t1 = T0 + dt.timedelta(minutes=10)
    monkeypatch.setattr(board, "now", lambda: t1)
    assert run_cli(cfg, personas, "intake", str(SPEC), "--id", "7", "--owner", "b1", "--session", "s2") == 0
    capsys.readouterr()
    assert read_owner_raw(cfg, "7") == {"batch": "b1", "session": "s2", "limit": 5, "active": "2026-11-28T12:10:00Z"}

    # Amend different batch with no --run-limit -> limit becomes null
    st = state.load(cfg, "7")
    st["status"] = "waiting"
    state.save(cfg, st)
    t2 = T0 + dt.timedelta(minutes=20)
    monkeypatch.setattr(board, "now", lambda: t2)
    assert run_cli(cfg, personas, "intake", str(SPEC), "--id", "7", "--owner", "b2", "--session", "s3") == 0
    capsys.readouterr()
    assert read_owner_raw(cfg, "7") == {"batch": "b2", "session": "s3", "limit": None, "active": "2026-11-28T12:20:00Z"}

    # Fresh item with no --run-limit -> limit is null; 64-char names and bounds 1 and 99 pass
    assert run_cli(cfg, personas, "intake", str(SPEC), "--id", "8",
                   "--owner", "a" * 64, "--session", "z" * 64, "--run-limit", "1") == 0
    assert read_owner_raw(cfg, "8")["limit"] == 1
    assert run_cli(cfg, personas, "intake", str(SPEC), "--id", "9",
                   "--owner", "b_9-1.a", "--session", "s_9-1.a", "--run-limit", "99") == 0
    assert read_owner_raw(cfg, "9")["limit"] == 99


# AC 2: Activity


def _make_owned_item(cfg: dict, item_id: str = "7", *, status: str = "running", stage: str = "build",
                     batch: str = "b1", session: str = "s1", limit: int | None = 2,
                     active: str = "2026-11-28T06:00:00Z") -> dict:
    st = state.new(item_id)
    st.update(stage=stage, status=status, limits={"usd": 100.0, "hours": 4.0, "rounds": 2},
              title=f"Item {item_id}")
    state.save(cfg, st)
    ow = {"batch": batch, "session": session, "limit": limit, "active": active}
    state.write_json(owner_path(cfg, item_id), ow)
    return ow


def test_six_commands_touch_active_including_refusals(tmp_path, monkeypatch, capsys):
    from wb import board, run

    cfg, personas = make_cfg(tmp_path)
    ans = tmp_path / "ans.md"
    ans.write_text("yes\n", encoding="utf-8")
    monkeypatch.setattr(run, "spawn", lambda argv, log: None)
    old = "2026-11-28T06:00:00Z"
    new_t = dt.datetime(2026, 11, 28, 12, 30, 0, tzinfo=dt.timezone.utc)
    new_str = "2026-11-28T12:30:00Z"
    monkeypatch.setattr(board, "now", lambda: new_t)

    cases = [
        ("intake", ["intake", str(SPEC), "--id", "7"], 1),              # running item refuses intake
        ("run-next", ["run-next", "7"], 0),                             # spawns detached run
        ("answer", ["answer", "7", "--file", str(ans)], 1),             # running item refuses answer (AC 2 mutant)
        ("rework", ["rework", "7", "--file", str(ans), "--by", "main"], 1),  # running item refuses rework
        ("gate", ["gate", "7"], 0),                                     # spawns detached gate
        ("record", ["record", "7", "pr", "--number", "12"], 0),         # records pr
    ]
    for name, argv, expected_code in cases:
        _make_owned_item(cfg, "7", status="running", active=old)
        code = run_cli(cfg, personas, *argv)
        capsys.readouterr()
        assert code == expected_code, name
        got = read_owner_raw(cfg, "7")
        assert got["active"] == new_str, name
        assert (got["batch"], got["session"], got["limit"]) == ("b1", "s1", 2)


def test_other_commands_leave_active_unchanged(tmp_path, monkeypatch, capsys):
    from wb import board, gate, run, watch

    cfg, personas = make_cfg(tmp_path)
    old = "2026-11-28T06:00:00Z"
    new_t = dt.datetime(2026, 11, 28, 13, 0, 0, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(board, "now", lambda: new_t)
    monkeypatch.setattr(run, "spawn", lambda argv, log: None)
    monkeypatch.setattr(run, "run_locked", lambda c, p, i: state.load(c, i))
    monkeypatch.setattr(gate, "gate", lambda c, i: "STOP test")
    monkeypatch.setattr(watch, "watch", lambda c, ids, timeout=0: (0, "WATCH: ok"))
    queue = tmp_path / "queue"
    queue.mkdir()

    _make_owned_item(cfg, "7", status="ready", stage="delivery", active=old)
    for argv in (
        ["status"],
        ["status", "7"],
        ["watch", "7"],
        ["deliver", "7"],
        ["pull-answers", "--queue", str(queue)],
        ["run-next", "7", "--foreground"],
        ["gate", "7", "--foreground"],
        ["hold", "7", "--clear"],
    ):
        run_cli(cfg, personas, *argv)
        capsys.readouterr()
        assert read_owner_raw(cfg, "7")["active"] == old, argv


def test_activity_no_owner_creates_no_file_and_bad_owner_is_left(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    st = state.new("7")
    st.update(stage="delivery", status="ready", limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st)
    before = sorted(p.name for p in state.item_dir(cfg, "7").iterdir())
    assert run_cli(cfg, personas, "record", "7", "pr", "--number", "5") == 0
    capsys.readouterr()
    after = sorted(p.name for p in state.item_dir(cfg, "7").iterdir())
    assert after == before or after == sorted([*before, "answer.flock"])
    assert not owner_path(cfg, "7").exists()
    assert not (state.item_dir(cfg, "7") / "owner.flock").exists()

    # Bad owner.json counts as no owner: no touch, no stderr message, left as is
    owner_path(cfg, "7").write_text("{bad json", encoding="utf-8")
    assert run_cli(cfg, personas, "record", "7", "pr", "--number", "6") == 0
    _, err = capsys.readouterr()
    assert err == ""
    assert owner_path(cfg, "7").read_text(encoding="utf-8") == "{bad json"


def test_activity_bad_or_unknown_id_keeps_error_of_today(tmp_path, capsys):
    cfg, personas = make_cfg(tmp_path)
    ans = tmp_path / "ans.md"
    ans.write_text("hi\n", encoding="utf-8")
    assert run_cli(cfg, personas, "answer", "nope", "--file", str(ans)) == 2
    assert "wb: no state of item nope" in capsys.readouterr().err
    assert not state.item_dir(cfg, "nope").exists()
    assert run_cli(cfg, personas, "answer", "../bad", "--file", str(ans)) == 2
    assert "wb: bad item id '../bad'" in capsys.readouterr().err


def test_activity_failed_write_warns_and_command_goes_on(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    _make_owned_item(cfg, "7", status="ready", stage="delivery", active="2026-11-28T06:00:00Z")
    real_write = state.write_json

    def fail_owner(path, data):
        if Path(path).name == "owner.json":
            raise PermissionError("read-only")
        return real_write(path, data)

    monkeypatch.setattr(state, "write_json", fail_owner)
    code = run_cli(cfg, personas, "record", "7", "pr", "--number", "9")
    out, err = capsys.readouterr()
    assert code == 0
    assert out.splitlines()[-1] == "WB: RECORD OK 7 pr"
    assert "wb: the owner time of item 7 was not written: read-only" in err
    assert state.load(cfg, "7")["records"]["pr"]["number"] == 9


# AC 3: claim and release


def _read_events(cfg: dict) -> list[dict]:
    from wb import events

    path = state.home(cfg) / events.FILE
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_claim_ok_moves_owner_and_overwrites_bad_owner(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    st = state.new("7")
    state.save(cfg, st)
    monkeypatch.setattr(board, "now", lambda: T0)

    code = run_cli(cfg, personas, "claim", "7", "--owner", "b1", "--session", "s1", "--run-limit", "4")
    out, err = capsys.readouterr()
    assert code == 0 and err == "" and out == "WB: CLAIM OK 7 b1 s1\n"
    assert read_owner_raw(cfg, "7") == {"batch": "b1", "session": "s1", "limit": 4, "active": T0_STR}
    assert _read_events(cfg) == []

    # Same batch, no --run-limit -> keeps limit 4
    t1 = T0 + dt.timedelta(minutes=5)
    monkeypatch.setattr(board, "now", lambda: t1)
    assert run_cli(cfg, personas, "claim", "7", "--owner", "b1", "--session", "s2") == 0
    assert capsys.readouterr().out == "WB: CLAIM OK 7 b1 s2\n"
    assert read_owner_raw(cfg, "7") == {"batch": "b1", "session": "s2", "limit": 4, "active": "2026-11-28T12:05:00Z"}

    # New batch, no --run-limit -> limit becomes null
    t2 = T0 + dt.timedelta(minutes=10)
    monkeypatch.setattr(board, "now", lambda: t2)
    assert run_cli(cfg, personas, "claim", "7", "--owner", "b2", "--session", "s3") == 0
    assert capsys.readouterr().out == "WB: CLAIM OK 7 b2 s3\n"
    assert read_owner_raw(cfg, "7") == {"batch": "b2", "session": "s3", "limit": None, "active": "2026-11-28T12:10:00Z"}

    # Bad owner.json is overwritten by claim
    owner_path(cfg, "7").write_text("not-json", encoding="utf-8")
    assert run_cli(cfg, personas, "claim", "7", "--owner", "b3", "--session", "s4", "--run-limit", "2") == 0
    assert capsys.readouterr().out == "WB: CLAIM OK 7 b3 s4\n"
    assert read_owner_raw(cfg, "7") == {"batch": "b3", "session": "s4", "limit": 2, "active": "2026-11-28T12:10:00Z"}

    # Missing or bad flags exit 2
    for bad in (["claim", "7", "--owner", "b1"], ["claim", "7", "--session", "s1"],
                ["claim", "7", "--owner", "b1", "--session", "s1", "--run-limit", "0"]):
        assert run_cli(cfg, personas, *bad) == 2
        capsys.readouterr()


@pytest.mark.parametrize("rec", [
    {"merge": {"sha": "a" * 40, "time": T0_STR, "by": "main"}},
    {"by_hand": {"note": "done", "time": T0_STR}},
])
def test_claim_closed_refuses(tmp_path, monkeypatch, capsys, rec):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    st = state.new("7")
    st["records"] = rec
    state.save(cfg, st)
    code = run_cli(cfg, personas, "claim", "7", "--owner", "b1", "--session", "s1")
    out, err = capsys.readouterr()
    assert code == 1 and err == ""
    assert out == "WB: CLAIM REFUSE 7 - item 7 is merged or closed by hand\n"
    assert not owner_path(cfg, "7").exists()


def test_claim_and_release_unknown_or_bad_id_exit_2(tmp_path, capsys):
    cfg, personas = make_cfg(tmp_path)
    for argv in (["claim", "nope", "--owner", "b1", "--session", "s1"], ["release", "nope"]):
        assert run_cli(cfg, personas, *argv) == 2
        assert "wb: no state of item nope" in capsys.readouterr().err
    for argv in (["claim", "../bad", "--owner", "b1", "--session", "s1"], ["release", "../bad"]):
        assert run_cli(cfg, personas, *argv) == 2
        assert "wb: bad item id '../bad'" in capsys.readouterr().err


def test_claim_and_release_work_during_live_run(tmp_path, monkeypatch, capsys):
    import os
    from wb import board, run

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    st = state.new("7")
    state.save(cfg, st)
    lock = run.lock_path(cfg, "7")
    lock.write_text(json.dumps({"pid": os.getpid(), "token": run.start_token(os.getpid())}), encoding="utf-8")
    assert run.holder(lock) == os.getpid()

    assert run_cli(cfg, personas, "claim", "7", "--owner", "b1", "--session", "s1") == 0
    assert capsys.readouterr().out == "WB: CLAIM OK 7 b1 s1\n"
    assert owner_path(cfg, "7").is_file()

    assert run_cli(cfg, personas, "release", "7") == 0
    assert capsys.readouterr().out == "WB: RELEASE OK 7\n"
    assert not owner_path(cfg, "7").exists()


def test_release_ok_event_no_owner_and_bad_owner(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    _make_owned_item(cfg, "7", batch="b1", session="s1", active=T0_STR)

    code = run_cli(cfg, personas, "release", "7")
    out, err = capsys.readouterr()
    assert code == 0 and err == "" and out == "WB: RELEASE OK 7\n"
    assert not owner_path(cfg, "7").exists()
    evs = _read_events(cfg)
    assert len(evs) == 1
    assert (evs[0]["kind"], evs[0]["item"], evs[0]["owner"], evs[0]["session"], evs[0]["reason"]) == (
        "owner_purged", "7", "b1", "s1", "released"
    )

    # Second release: no owner -> same line, no new event
    assert run_cli(cfg, personas, "release", "7") == 0
    assert capsys.readouterr().out == "WB: RELEASE OK 7\n"
    assert len(_read_events(cfg)) == 1

    # Unowned item with no owner.flock -> release creates no flock and no event
    st = state.new("8")
    state.save(cfg, st)
    assert run_cli(cfg, personas, "release", "8") == 0
    assert capsys.readouterr().out == "WB: RELEASE OK 8\n"
    assert not (state.item_dir(cfg, "8") / "owner.flock").exists()
    assert len(_read_events(cfg)) == 1

    # Bad owner.json -> counts as no owner, RELEASE OK, no event, file left
    owner_path(cfg, "8").write_text("{corrupt", encoding="utf-8")
    assert run_cli(cfg, personas, "release", "8") == 0
    assert capsys.readouterr().out == "WB: RELEASE OK 8\n"
    assert owner_path(cfg, "8").read_text(encoding="utf-8") == "{corrupt"
    assert len(_read_events(cfg)) == 1


def test_claim_and_release_failed_io_exit_2_no_event(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    _make_owned_item(cfg, "7")

    # Failed write in claim
    real_write = state.write_json

    def fail_write(path, data):
        if Path(path).name == "owner.json":
            raise PermissionError("no write")
        return real_write(path, data)

    monkeypatch.setattr(state, "write_json", fail_write)
    code = run_cli(cfg, personas, "claim", "7", "--owner", "b2", "--session", "s2")
    out, err = capsys.readouterr()
    assert code == 2 and out == "" and "wb: no write" in err

    # Failed delete in release
    real_unlink = Path.unlink

    def fail_unlink(self, *a, **k):
        if self.name == "owner.json":
            raise PermissionError("no delete")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", fail_unlink)
    code = run_cli(cfg, personas, "release", "7")
    out, err = capsys.readouterr()
    assert code == 2 and out == "" and "wb: no delete" in err
    assert _read_events(cfg) == []


# AC 4: The board


def _write_live_lock(cfg: dict, item_id: str) -> None:
    import os
    from wb import run

    lock = run.lock_path(cfg, item_id)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(json.dumps({"pid": os.getpid(), "token": run.start_token(os.getpid())}), encoding="utf-8")


def test_board_no_state_home_and_no_managed_items(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    assert not state.home(cfg).exists()
    code = run_cli(cfg, personas, "board")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert out.splitlines() == [
        "No active Mr Meeseeks work.",
        "runs total=0/6",
    ]

    # Unmanaged running item still counts in runs total
    st = state.new("u1")
    st.update(stage="build", status="running", limits={"usd": 100.0, "hours": 4.0, "rounds": 2}, title="Unmanaged")
    state.save(cfg, st)
    _write_live_lock(cfg, "u1")
    code = run_cli(cfg, personas, "board")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert out.splitlines() == [
        "No active Mr Meeseeks work.",
        "runs total=1/6",
    ]


def test_board_exact_lines(tmp_path, monkeypatch, capsys):
    from wb import board, events

    cfg, personas = make_cfg(tmp_path)
    cfg["board"] = {"stale_hours": 6, "run_cap": 8, "hosts": {"fake-builder": "host-a"}}
    cfg["gate"] = {
        "hosts": ["h1", "h2"],
        "repo_empty": {"hosts": []},
        "repo_custom": {"hosts": ["h3"]},
    }
    monkeypatch.setattr(board, "now", lambda: T0)

    # Item 10: managed alpha, live run, mapped host, default gate hosts, multiline title, events + bad line
    st10 = state.new("10")
    st10.update(stage="build", status="running", title="Fix\n  the   board",
                open_step={"runner": "fake-builder"},
                limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st10)
    t_10 = "2026-11-28T11:50:00Z"
    state.write_json(owner_path(cfg, "10"), {"batch": "alpha", "session": "s1", "limit": 3, "active": t_10})
    _write_live_lock(cfg, "10")

    # Item 20: managed alpha, newer active (limit 5 wins), live run, unmapped runner, empty repo hosts, null title
    st20 = state.new("20")
    st20.update(stage="review", status="running", title=None,
                open_step={"runner": "unmapped-runner"},
                work={"folder": None, "branch": "feature/20", "base": "main", "repo": "repo_empty", "url": None},
                limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st20)
    state.write_json(owner_path(cfg, "20"),
                     {"batch": "alpha", "session": "s2", "limit": 5, "active": "2026-11-28T11:55:00Z"})
    _write_live_lock(cfg, "20")

    # Item 30: managed beta, ready with live gate lock (NOT counted in runs or total!), no open_step, repo_custom hosts
    st30 = state.new("30")
    st30.update(stage="delivery", status="ready", title="Gate running",
                open_step=None,
                work={"folder": None, "branch": "feature/30", "base": "main", "repo": "repo_custom", "url": None},
                limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st30)
    state.write_json(owner_path(cfg, "30"),
                     {"batch": "beta", "session": "s3", "limit": None, "active": "2026-11-28T11:59:00Z"})
    _write_live_lock(cfg, "30")

    # Item 40: managed beta, waiting, NO live run (even though open_step set, on=- tests=-)
    st40 = state.new("40")
    st40.update(stage="build", status="waiting", title="Needs answer",
                question={"case": 2, "text": "Which way?"},
                open_step={"runner": "fake-builder"},
                limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st40)
    state.write_json(owner_path(cfg, "40"),
                     {"batch": "beta", "session": "s4", "limit": None, "active": "2026-11-28T11:58:00Z"})

    # Item 50: unmanaged running live item (counted in total, not in batches or item lines)
    st50 = state.new("50")
    st50.update(stage="build", status="running", title="Unmanaged running",
                limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st50)
    _write_live_lock(cfg, "50")

    # Item 60: bad owner.json -> not managed
    st60 = state.new("60")
    st60.update(stage="build", status="waiting", title="Bad owner",
                question={"case": 2, "text": "q"},
                limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st60)
    owner_path(cfg, "60").write_text("{corrupt", encoding="utf-8")

    # Bad state folder with good owner.json -> skipped by read_items
    bad_dir = state.home(cfg) / "99"
    bad_dir.mkdir(parents=True)
    (bad_dir / "state.json").write_text("{bad", encoding="utf-8")
    state.write_json(bad_dir / "owner.json",
                     {"batch": "ghost", "session": "s9", "limit": 1, "active": T0_STR})

    # Events file with 2 events for item 10 and a corrupt line
    ev_path = state.home(cfg) / events.FILE
    ev_path.write_text(
        json.dumps({"v": 1, "time": "2026-11-28T10:00:00Z", "kind": "intake", "item": "10"}) + "\n"
        + "{not valid json\n"
        + json.dumps({"v": 1, "time": "2026-11-28T11:45:00Z", "kind": "step_start", "item": "10"}) + "\n",
        encoding="utf-8",
    )

    code = run_cli(cfg, personas, "board")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert out.splitlines() == [
        "10 stage=build status=running state=running owner=alpha session=s1 on=host-a tests=h1,h2 last=2026-11-28T11:45:00Z title=Fix the board",
        "20 stage=review status=running state=running owner=alpha session=s2 on=unmapped-runner tests=- last=- title=-",
        "30 stage=delivery status=ready state=gate-pending owner=beta session=s3 on=- tests=h3 last=- title=Gate running",
        "40 stage=build status=waiting state=waiting owner=beta session=s4 on=- tests=- last=- title=Needs answer",
        "batch alpha items=10,20 limit=5 runs=2",
        "batch beta items=30,40 limit=- runs=0",
        "runs total=3/8",
    ]
    # Board does not touch active
    assert read_owner_raw(cfg, "10")["active"] == t_10


def test_board_limit_tie_lowest_id_and_bad_gate_type_prints_dash(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    cfg["gate"] = "not-a-table"
    monkeypatch.setattr(board, "now", lambda: T0)
    for item_id, lim in (("a2", 7), ("a1", 2)):
        st = state.new(item_id)
        st.update(stage="build", status="running", title=f"Item {item_id}",
                  open_step={"runner": "r1"}, limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
        state.save(cfg, st)
        state.write_json(owner_path(cfg, item_id),
                         {"batch": "b1", "session": "s1", "limit": lim, "active": T0_STR})
        _write_live_lock(cfg, item_id)

    code = run_cli(cfg, personas, "board")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    lines = out.splitlines()
    assert "tests=-" in lines[0] and "tests=-" in lines[1]
    assert "batch b1 items=a1,a2 limit=2 runs=2" in lines


# AC 5: Purge


def test_purge_reasons_edges_and_state_unchanged(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)

    # p1: closed by hand + merge -> closed_by_hand wins
    st1 = state.new("p1")
    st1.update(stage="delivery", status="ready", title="Hand",
               records={"merge": {"sha": "a" * 40, "time": T0_STR, "by": "main"},
                        "by_hand": {"note": "done", "time": T0_STR}},
               limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st1)
    state.write_json(owner_path(cfg, "p1"), {"batch": "b1", "session": "s1", "limit": 2, "active": T0_STR})

    # p2: merged only -> merged
    st2 = state.new("p2")
    st2.update(stage="delivery", status="ready", title="Merged",
               records={"merge": {"sha": "b" * 40, "time": T0_STR, "by": "main"}},
               limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st2)
    state.write_json(owner_path(cfg, "p2"), {"batch": "b1", "session": "s2", "limit": 2, "active": T0_STR})

    # p3: stale (6h + 1s old, no live run) -> stale
    _make_owned_item(cfg, "p3", batch="b2", session="s3", active="2026-11-28T05:59:59Z")

    # p4: 6h + 1s old, WITH live gate lock -> kept (kills mutant: no live-run check)
    _make_owned_item(cfg, "p4", status="ready", stage="delivery", batch="b2", session="s4",
                     active="2026-11-28T05:59:59Z")
    _write_live_lock(cfg, "p4")

    # p5: exactly 6h old, no live run -> kept (strictly older than)
    _make_owned_item(cfg, "p5", batch="b2", session="s5", active="2026-11-28T06:00:00Z")

    # p6: bad owner.json on a merged item -> left untouched, no event
    st6 = state.new("p6")
    st6.update(stage="delivery", status="ready", title="Corrupt",
               records={"merge": {"sha": "c" * 40, "time": T0_STR, "by": "main"}},
               limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st6)
    owner_path(cfg, "p6").write_text("{bad", encoding="utf-8")

    before_states = {i: (state.item_dir(cfg, i) / "state.json").read_bytes() for i in ("p1", "p2", "p3")}

    code = run_cli(cfg, personas, "board")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert not owner_path(cfg, "p1").exists()
    assert not owner_path(cfg, "p2").exists()
    assert not owner_path(cfg, "p3").exists()
    assert owner_path(cfg, "p4").is_file()
    assert owner_path(cfg, "p5").is_file()
    assert owner_path(cfg, "p6").read_text(encoding="utf-8") == "{bad"

    for i, raw in before_states.items():
        assert (state.item_dir(cfg, i) / "state.json").read_bytes() == raw

    evs = _read_events(cfg)
    assert [(e["item"], e["kind"], e["owner"], e["session"], e["reason"]) for e in evs] == [
        ("p1", "owner_purged", "b1", "s1", "closed_by_hand"),
        ("p2", "owner_purged", "b1", "s2", "merged"),
        ("p3", "owner_purged", "b2", "s3", "stale"),
    ]
    item_lines = [line for line in out.splitlines() if " stage=" in line]
    assert [line.split()[0] for line in item_lines] == ["p4", "p5"]


def test_purge_rereads_under_lock_keeps_newer_active(tmp_path, monkeypatch, capsys):
    from contextlib import contextmanager
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    _make_owned_item(cfg, "r1", batch="b1", session="s1", active="2026-11-28T04:00:00Z")

    real_lock = board.owner_lock
    updated = {"batch": "b1", "session": "s1", "limit": 2, "active": T0_STR}

    @contextmanager
    def racing_lock(folder):
        with real_lock(folder):
            # Another process updated owner.json before we took the lock
            state.write_json(folder / board.FILE, updated)
            yield

    monkeypatch.setattr(board, "owner_lock", racing_lock)
    code = run_cli(cfg, personas, "board")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert read_owner_raw(cfg, "r1") == updated
    assert _read_events(cfg) == []
    assert any(line.startswith("r1 stage=") for line in out.splitlines())


def test_purge_failed_delete_warns_and_goes_on(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    _make_owned_item(cfg, "f1", batch="b1", session="s1", active="2026-11-28T04:00:00Z")
    _make_owned_item(cfg, "f2", batch="b1", session="s2", active="2026-11-28T04:00:00Z")

    real_unlink = Path.unlink

    def fail_f1(self, *a, **k):
        if self == owner_path(cfg, "f1"):
            raise PermissionError("busy")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", fail_f1)
    code = run_cli(cfg, personas, "board")
    out, err = capsys.readouterr()
    assert code == 0
    assert "wb: the owner of item f1 was not purged: busy" in err
    assert owner_path(cfg, "f1").is_file()
    assert not owner_path(cfg, "f2").exists()
    evs = _read_events(cfg)
    assert [(e["item"], e["reason"]) for e in evs] == [("f2", "stale")]
    assert any(line.startswith("f1 stage=") for line in out.splitlines())
    assert not any(line.startswith("f2 stage=") for line in out.splitlines())


# AC 6: --all


def test_board_all_purged_lines_and_edges(tmp_path, monkeypatch, capsys):
    from wb import board, events

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)

    # Managed item m1 so batch lines exist
    _make_owned_item(cfg, "m1", batch="alpha", session="s0", limit=3, active=T0_STR)

    # Unowned items in read_items: q1 (1d old, 2 purge events), q2 (7d old exact), q3 (7d+1s old), q4 (8d old)
    for iid, title in (("q1", "First\n  purged"), ("q2", None), ("q3", "Too old edge"), ("q4", "Eight days")):
        st = state.new(iid)
        st.update(stage="delivery", status="ready", title=title,
                  limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
        state.save(cfg, st)

    # Reclaimed item r2: purged 1d ago, now owned again -> must NOT appear as purged
    _make_owned_item(cfg, "r2", batch="beta", session="s9", limit=None, active=T0_STR)

    t_1d = "2026-11-27T12:00:00Z"
    t_2d = "2026-11-26T12:00:00Z"
    t_7d = "2026-11-21T12:00:00Z"
    t_7d1s = "2026-11-21T11:59:59Z"
    t_8d = "2026-11-20T12:00:00Z"

    ev_lines = [
        "{not json",
        json.dumps({"v": 1, "time": "bad-time", "kind": "owner_purged", "item": "q1",
                    "owner": "x", "session": "y", "reason": "stale"}),
        json.dumps({"v": 1, "time": t_2d, "kind": "owner_purged", "item": "q1",
                    "owner": "old", "session": "s_old", "reason": "stale"}),
        json.dumps({"v": 1, "time": t_1d, "kind": "owner_purged", "item": "q1",
                    "owner": "b1", "session": "s1", "reason": "released"}),
        json.dumps({"v": 1, "time": t_7d, "kind": "owner_purged", "item": "q2",
                    "owner": "b2", "session": "s2", "reason": "merged"}),
        json.dumps({"v": 1, "time": t_7d1s, "kind": "owner_purged", "item": "q3",
                    "owner": "b3", "session": "s3", "reason": "stale"}),
        json.dumps({"v": 1, "time": t_8d, "kind": "owner_purged", "item": "q4",
                    "owner": "b4", "session": "s4", "reason": "stale"}),
        json.dumps({"v": 1, "time": t_1d, "kind": "owner_purged", "item": "r2",
                    "owner": "oldb", "session": "olds", "reason": "stale"}),
        # Event for an item with no state folder -> skipped
        json.dumps({"v": 1, "time": t_1d, "kind": "owner_purged", "item": "ghost",
                    "owner": "bg", "session": "sg", "reason": "stale"}),
    ]
    (state.home(cfg) / events.FILE).write_text("\n".join(ev_lines) + "\n", encoding="utf-8")

    # Without --all: no purged lines
    assert run_cli(cfg, personas, "board") == 0
    out_plain = capsys.readouterr().out.splitlines()
    assert not any(" purged=" in line for line in out_plain)

    # With --all: q1 and q2 appear sorted by id, BEFORE the batch lines
    code = run_cli(cfg, personas, "board", "--all")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    got = out.splitlines()
    assert got == [
        f"m1 stage=build status=running state=ready-to-build owner=alpha session=s0 on=- tests=- last=- title=Item m1",
        f"r2 stage=build status=running state=ready-to-build owner=beta session=s9 on=- tests=- last={t_1d} title=Item r2",
        f"q1 purged={t_1d} reason=released owner=b1 session=s1 title=First purged",
        f"q2 purged={t_7d} reason=merged owner=b2 session=s2 title=-",
        "batch alpha items=m1 limit=3 runs=0",
        "batch beta items=r2 limit=- runs=0",
        "runs total=0/6",
    ]


def test_board_all_with_no_managed_items_still_prints_no_active_line(tmp_path, monkeypatch, capsys):
    from wb import board, events

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    st = state.new("q1")
    st.update(stage="delivery", status="ready", title="Done", limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st)
    t_1d = "2026-11-27T12:00:00Z"
    (state.home(cfg) / events.FILE).write_text(
        json.dumps({"v": 1, "time": t_1d, "kind": "owner_purged", "item": "q1",
                    "owner": "b1", "session": "s1", "reason": "merged"}) + "\n",
        encoding="utf-8",
    )
    code = run_cli(cfg, personas, "board", "--all")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert out.splitlines() == [
        "No active Mr Meeseeks work.",
        f"q1 purged={t_1d} reason=merged owner=b1 session=s1 title=Done",
        "runs total=0/6",
    ]


# AC 7: Config


@pytest.mark.parametrize("bad_board", [
    "not-a-table",
    {"stale_hours": 0},
    {"stale_hours": -1},
    {"stale_hours": float("inf")},
    {"stale_hours": float("nan")},
    {"stale_hours": True},
    {"stale_hours": "6"},
    {"run_cap": 0},
    {"run_cap": -2},
    {"run_cap": 1.5},
    {"run_cap": True},
    {"run_cap": "6"},
    {"hosts": ["h1"]},
    {"hosts": "h1"},
    {"hosts": {"r1": 123}},
    {"hosts": {"r1": True}},
])
def test_board_bad_config_exit_2_and_purges_nothing(tmp_path, monkeypatch, capsys, bad_board):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    cfg["board"] = bad_board
    monkeypatch.setattr(board, "now", lambda: T0)
    _make_owned_item(cfg, "s1", active="2026-11-28T01:00:00Z")

    code = run_cli(cfg, personas, "board")
    out, err = capsys.readouterr()
    assert code == 2 and out == "" and err.startswith("wb: ")
    assert owner_path(cfg, "s1").is_file()
    assert _read_events(cfg) == []


def test_board_valid_float_stale_and_other_commands_ignore_bad_board(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    cfg["board"] = {"stale_hours": 0.5, "run_cap": 4, "hosts": {"r1": "h1"}}
    _make_owned_item(cfg, "s1", active="2026-11-28T11:29:59Z")  # 30m+1s old -> purged
    assert run_cli(cfg, personas, "board") == 0
    capsys.readouterr()
    assert not owner_path(cfg, "s1").exists()

    # Other commands ignore bad [board]
    cfg["board"] = {"stale_hours": -5, "run_cap": 0, "hosts": 42}
    assert run_cli(cfg, personas, "status") == 0
    assert run_cli(cfg, personas, "claim", "s1", "--owner", "b1", "--session", "sess1") == 0
    assert run_cli(cfg, personas, "release", "s1") == 0
    capsys.readouterr()


def test_example_config_has_board_table_with_comment():
    import tomllib
    from conftest import ROOT

    path = ROOT / "config" / "workbench.example.toml"
    text = path.read_text(encoding="utf-8")
    assert "[board]" in text
    block = text.split("[board]", 1)[1].split("\n[", 1)[0]
    assert "#" in block
    with path.open("rb") as f:
        cfg = tomllib.load(f)
    assert cfg["board"]["stale_hours"] == 6
    assert cfg["board"]["run_cap"] == 6
    assert isinstance(cfg["board"].get("hosts", {}), dict)


# AC 8: Notify and docs


def test_owner_purged_is_quiet_and_sends_no_push(tmp_path, monkeypatch):
    from wb import events, notify

    assert "owner_purged" in notify.QUIET_KINDS
    cfg, _ = make_cfg(tmp_path)
    cfg["notify"]["command"] = ["echo"]
    home = state.home(cfg)
    home.mkdir(parents=True)
    pushes = []
    monkeypatch.setattr(notify, "send", lambda cmd, push: (pushes.append(push), None)[1])

    t1 = dt.datetime(2026, 11, 28, 12, 0, 0, tzinfo=dt.timezone.utc)
    assert notify.run(cfg, now=t1) == (0, 0, 0)  # initialize offset
    events.append(cfg, "owner_purged", "7", owner="b1", session="s1", reason="released")
    t2 = dt.datetime(2026, 11, 28, 12, 35, 0, tzinfo=dt.timezone.utc)  # past fyi_minutes, outside quiet
    assert notify.run(cfg, now=t2) == (0, 0, 0)
    assert pushes == []
    ns = state.read_json(home / notify.STATE, "notify state")
    assert ns["fyi"] == []


def test_readme_and_docstrings_state_board_claim_release_and_owner_purged():
    from conftest import ROOT
    from wb import cli, events, notify

    text = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    commands = text.split("\n## Commands\n", 1)[1].split("\n## ", 1)[0]
    for cmd in ("python -m wb claim <id> --owner <batch> --session <sid> [--run-limit <n>]",
                "python -m wb release <id>",
                "python -m wb board [--all]"):
        assert cmd in commands and cmd in cli.__doc__, cmd
    assert "--owner <batch> --session <sid> [--run-limit <n>]" in commands
    assert "--owner <batch> --session <sid> [--run-limit <n>]" in cli.__doc__

    rows = {name: [line for line in commands.splitlines() if line.startswith(f"| `{name}` |")]
            for name in ("intake", "claim", "release", "board", "notify")}
    for name, found in rows.items():
        assert len(found) == 1, name
    row = {name: found[0] for name, found in rows.items()}

    for flag in ("--owner", "--session", "--run-limit", "`owner.json`"):
        assert flag in row["intake"], flag
    for pin in ("`WB: CLAIM OK <id> <batch> <sid>`", "`WB: CLAIM REFUSE <id> - item <id> is merged or closed by hand`",
                "--run-limit"):
        assert pin in row["claim"], pin
    for pin in ("`WB: RELEASE OK <id>`", "`owner_purged`", "`released`"):
        assert pin in row["release"], pin
    for pin in ("`--all`", "`closed_by_hand`", "`merged`", "`stale`", "`board.stale_hours`", "`board.run_cap`",
                "`No active Mr Meeseeks work.`", "`runs total=<n>/<cap>`"):
        assert pin in row["board"], pin
    assert "`owner_purged`" in row["notify"]

    folder = text.split("\n## The item folder\n", 1)[1].split("\n## ", 1)[0]
    assert "`owner.json`" in folder and "`owner.flock`" in folder

    assert "owner_purged" in cli.__doc__
    assert "owner_purged" in events.__doc__ and "wb release" in events.__doc__ and "wb board" in events.__doc__
    assert "owner_purged" in notify.__doc__


def test_board_handles_non_utf8_bad_time_events_and_huge_stale_hours(tmp_path, monkeypatch, capsys):
    from wb import board, events

    cfg, personas = make_cfg(tmp_path)
    cfg["board"] = {"stale_hours": 1e30, "run_cap": 6, "hosts": {}}
    monkeypatch.setattr(board, "now", lambda: T0)
    _make_owned_item(cfg, "e1", batch="b1", session="s1", active="2026-11-28T01:00:00Z")
    good_t = "2026-11-28T10:00:00Z"
    (state.home(cfg) / events.FILE).write_bytes(
        json.dumps({"v": 1, "time": good_t, "kind": "intake", "item": "e1"}).encode("utf-8") + b"\n"
        + b"\xff\xfe bad bytes\n"
        + json.dumps({"v": 1, "time": "bad time\nbreak", "kind": "intake", "item": "e1"}).encode("utf-8") + b"\n"
    )
    code = run_cli(cfg, personas, "board")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert f"last={good_t}" in out.splitlines()[0]
    assert owner_path(cfg, "e1").is_file()


def test_purge_rechecks_live_run_under_lock_before_stale_delete(tmp_path, monkeypatch, capsys):
    """A run that starts after the live-run snapshot of wb board keeps the stale owner (review round 1)."""
    from contextlib import contextmanager
    from wb import board, run

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    first = _make_owned_item(cfg, "r2", status="ready", stage="delivery", batch="b1", session="s1",
                             active="2026-11-28T04:00:00Z")
    assert run.holder(run.lock_path(cfg, "r2")) is None  # not live at the snapshot

    real_lock = board.owner_lock

    @contextmanager
    def run_starts_lock(folder):
        with real_lock(folder):
            # A delivery took the run lock after the snapshot, before the purge of the item
            _write_live_lock(cfg, "r2")
            yield

    monkeypatch.setattr(board, "owner_lock", run_starts_lock)
    code = run_cli(cfg, personas, "board")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert read_owner_raw(cfg, "r2") == first
    assert _read_events(cfg) == []
    assert any(line.startswith("r2 stage=") for line in out.splitlines())


def test_purge_live_run_recheck_does_not_keep_merged_or_closed_owner(tmp_path, monkeypatch, capsys):
    """The recheck applies to the stale reason only: a merged item with a live run is still purged."""
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    st = state.new("m1")
    st.update(stage="delivery", status="ready", title="Merged live",
              records={"merge": {"sha": "d" * 40, "time": T0_STR, "by": "main"}},
              limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st)
    state.write_json(owner_path(cfg, "m1"), {"batch": "b1", "session": "s1", "limit": None, "active": T0_STR})
    _write_live_lock(cfg, "m1")
    code = run_cli(cfg, personas, "board")
    capsys.readouterr()
    assert code == 0
    assert not owner_path(cfg, "m1").exists()
    assert [(e["item"], e["reason"]) for e in _read_events(cfg)] == [("m1", "merged")]


def test_owner_with_bad_session_counts_as_no_owner(tmp_path, monkeypatch, capsys):
    """A hand-edited owner.json with a bad session is no owner: not on the board, not purged, not touched."""
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    _make_owned_item(cfg, "v1", batch="b1", session="s1", active=T0_STR)
    for bad in ("bad session", "-s1", "", "s" * 65, 7, None):
        raw = {"batch": "b1", "session": bad, "limit": 2, "active": "2026-11-28T01:00:00Z"}
        state.write_json(owner_path(cfg, "v1"), raw)
        assert board.read_owner(state.item_dir(cfg, "v1")) is None
        code = run_cli(cfg, personas, "board")
        out, err = capsys.readouterr()
        assert code == 0 and err == ""
        assert out.splitlines() == ["No active Mr Meeseeks work.", "runs total=0/6"]
        assert read_owner_raw(cfg, "v1") == raw  # left as is: no purge of a bad file
        assert _read_events(cfg) == []


def test_touch_is_file_error_warns_and_command_goes_on(tmp_path, monkeypatch, capsys):
    """An OSError of the is_file check of touch prints the AC 2 line; the command goes on."""
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    _make_owned_item(cfg, "7", status="ready", stage="delivery", active="2026-11-28T06:00:00Z")
    real_is_file = Path.is_file

    def fail_is_file(self, *a, **k):
        if self.name == "owner.json":
            raise PermissionError("no access")
        return real_is_file(self, *a, **k)

    monkeypatch.setattr(Path, "is_file", fail_is_file)
    code = run_cli(cfg, personas, "record", "7", "pr", "--number", "9")
    out, err = capsys.readouterr()
    assert code == 0
    assert out.splitlines()[-1] == "WB: RECORD OK 7 pr"
    assert "wb: the owner time of item 7 was not written: no access" in err
    assert state.load(cfg, "7")["records"]["pr"]["number"] == 9


# Flags and board.quiet_hours


def test_flags_conditions_priority_format_and_clear(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)

    # f1: waiting, no lock, 2h00m01s ago -> waiting on owner, 2h00m (exact-seconds edge + rounded down)
    _make_owned_item(cfg, "f1", status="waiting", active="2026-11-28T09:59:59Z")
    # f2: waiting WITH live lock, 3h05m59s ago -> waiting on owner wins over live lock, 3h05m
    _make_owned_item(cfg, "f2", status="waiting", active="2026-11-28T08:54:01Z")
    _write_live_lock(cfg, "f2")
    # f3: running WITH live lock, 26h05m45s ago -> owner silent, run active, 26h05m (multi-digit H, 2-digit MM)
    _make_owned_item(cfg, "f3", status="running", active="2026-11-27T09:54:15Z")
    _write_live_lock(cfg, "f3")
    # f4: ready WITH live lock (gate/deliver lock), 2h30m00s ago -> owner silent, run active, 2h30m
    _make_owned_item(cfg, "f4", stage="delivery", status="ready", active="2026-11-28T09:30:00Z")
    _write_live_lock(cfg, "f4")
    # f5: running, no lock, 4h00m00s ago -> quiet, 4h00m
    _make_owned_item(cfg, "f5", status="running", active="2026-11-28T08:00:00Z")
    # f6: waiting, exact 2h00m00s ago -> at limit, no flag
    _make_owned_item(cfg, "f6", status="waiting", active="2026-11-28T10:00:00Z")
    # f7: future active -> negative idle, no flag
    _make_owned_item(cfg, "f7", status="running", active="2026-11-28T12:30:00Z")

    snap = board.snapshot(cfg, purge=False)
    by_id = {m["id"]: m["flag"] for m in snap["managed"]}
    assert by_id["f1"] == {"slug": "waiting-on-owner", "label": "waiting on owner", "css": "flag-waiting", "idle": "2h00m"}
    assert by_id["f2"] == {"slug": "waiting-on-owner", "label": "waiting on owner", "css": "flag-waiting", "idle": "3h05m"}
    assert by_id["f3"] == {"slug": "owner-silent-run-active", "label": "owner silent, run active", "css": "flag-silent", "idle": "26h05m"}
    assert by_id["f4"] == {"slug": "owner-silent-run-active", "label": "owner silent, run active", "css": "flag-silent", "idle": "2h30m"}
    assert by_id["f5"] == {"slug": "quiet", "label": "quiet", "css": "flag-quiet", "idle": "4h00m"}
    assert by_id["f6"] is None
    assert by_id["f7"] is None

    # A new active clears the flag
    assert run_cli(cfg, personas, "record", "f5", "pr", "--number", "42") == 0
    capsys.readouterr()
    snap2 = board.snapshot(cfg, purge=False)
    assert {m["id"]: m["flag"] for m in snap2["managed"]}["f5"] is None

    # Fractional quiet_hours (0.25 = 15m): 15m00s -> no flag, 16m40s -> 0h16m
    cfg["board"] = {"quiet_hours": 0.25}
    _make_owned_item(cfg, "q_at", status="running", active="2026-11-28T11:45:00Z")
    _make_owned_item(cfg, "q_over", status="running", active="2026-11-28T11:43:20Z")
    snap3 = board.snapshot(cfg, purge=False)
    by_id3 = {m["id"]: m["flag"] for m in snap3["managed"]}
    assert by_id3["q_at"] is None
    assert by_id3["q_over"] == {"slug": "quiet", "label": "quiet", "css": "flag-quiet", "idle": "0h16m"}


@pytest.mark.parametrize("bad_quiet", [0, -1, float("inf"), float("nan"), True, False, "2", None])
def test_quiet_hours_bad_config_exits_2_before_purge(tmp_path, monkeypatch, capsys, bad_quiet):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    cfg["board"] = {"quiet_hours": bad_quiet}
    monkeypatch.setattr(board, "now", lambda: T0)
    _make_owned_item(cfg, "s1", active="2026-11-28T01:00:00Z")

    code = run_cli(cfg, personas, "board")
    out, err = capsys.readouterr()
    assert code == 2 and out == ""
    assert err == "wb: the config key board.quiet_hours must be a finite number above 0\n"
    assert owner_path(cfg, "s1").is_file()
    assert _read_events(cfg) == []


# Command flag fields and --flagged


def test_board_flag_fields_and_flagged(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)

    # 10: fresh (1h) -> unflagged
    _make_owned_item(cfg, "10", stage="build", status="running", batch="alpha", session="s1", limit=3,
                     active="2026-11-28T11:00:00Z")
    # 20: waiting (2h05m) -> waiting-on-owner
    _make_owned_item(cfg, "20", stage="build", status="waiting", batch="alpha", session="s2", limit=None,
                     active="2026-11-28T09:55:00Z")
    # 30: running + live lock (3h00m) -> owner-silent-run-active
    _make_owned_item(cfg, "30", stage="build", status="running", batch="beta", session="s3", limit=None,
                     active="2026-11-28T09:00:00Z")
    _write_live_lock(cfg, "30")
    # 40: running, no lock (4h10m) -> quiet
    _make_owned_item(cfg, "40", stage="build", status="running", batch="beta", session="s4", limit=None,
                     active="2026-11-28T07:50:00Z")
    # 50: stale (7h, no lock) -> purged by --flagged
    _make_owned_item(cfg, "50", stage="build", status="running", batch="gamma", session="s5", limit=None,
                     active="2026-11-28T05:00:00Z")

    code = run_cli(cfg, personas, "board", "--flagged")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    flagged_lines = [
        "20 stage=build status=waiting state=waiting owner=alpha session=s2 on=- tests=- last=- flag=waiting-on-owner idle=2h05m title=Item 20",
        "30 stage=build status=running state=running owner=beta session=s3 on=- tests=- last=- flag=owner-silent-run-active idle=3h00m title=Item 30",
        "40 stage=build status=running state=ready-to-build owner=beta session=s4 on=- tests=- last=- flag=quiet idle=4h10m title=Item 40",
    ]
    assert out.splitlines() == flagged_lines
    assert not owner_path(cfg, "50").exists()
    assert [(e["item"], e["reason"]) for e in _read_events(cfg)] == [("50", "stale")]

    # Plain `wb board`: unflagged line unchanged, flagged lines carry flag=... idle=... before title=
    code = run_cli(cfg, personas, "board")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert out.splitlines() == [
        "10 stage=build status=running state=ready-to-build owner=alpha session=s1 on=- tests=- last=- title=Item 10",
        *flagged_lines,
        "batch alpha items=10,20 limit=3 runs=0",
        "batch beta items=30,40 limit=- runs=1",
        "runs total=1/6",
    ]

    # --flagged with --all: argparse error, exit 2
    for argv in (["board", "--flagged", "--all"], ["board", "--all", "--flagged"]):
        code = run_cli(cfg, personas, *argv)
        out, err = capsys.readouterr()
        assert code == 2 and out == "" and "not allowed with" in err


def test_board_flagged_none_and_bad_config(tmp_path, monkeypatch, capsys):
    from wb import board

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)

    _make_owned_item(cfg, "10", active="2026-11-28T11:30:00Z")
    st_m = state.new("20")
    st_m.update(stage="delivery", status="ready", title="Merged",
                records={"merge": {"sha": "a" * 40, "time": T0_STR, "by": "main"}},
                limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st_m)
    state.write_json(owner_path(cfg, "20"), {"batch": "b1", "session": "s2", "limit": None, "active": T0_STR})

    # Bad config exits 2 before purging item 20
    cfg["board"] = {"quiet_hours": 0}
    code = run_cli(cfg, personas, "board", "--flagged")
    out, err = capsys.readouterr()
    assert code == 2 and out == ""
    assert err == "wb: the config key board.quiet_hours must be a finite number above 0\n"
    assert owner_path(cfg, "20").is_file()

    # Valid config: purges item 20 and prints No flagged items.
    cfg["board"] = {"quiet_hours": 2}
    code = run_cli(cfg, personas, "board", "--flagged")
    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert out.splitlines() == ["No flagged items."]
    assert not owner_path(cfg, "20").exists()
    assert [(e["item"], e["reason"]) for e in _read_events(cfg)] == [("20", "merged")]
