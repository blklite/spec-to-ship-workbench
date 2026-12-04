"""a run takes run.lock under answer.flock, so it never starts between the checks of
`wb approve <id> high` and its save; intake saves under answer.flock (tests in test_wb_intake.py)."""

from __future__ import annotations

import errno
import io
import os
import sys
import threading

import pytest

from runner import UsageError
from wb import machine, run, state
from wb.cli import main
from wb_fakes import GOOD_SPEC_TEXT, start


class Terminal(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def high(tmp_path, monkeypatch):
    """A High tier item at case 3 after its spec check: (cfg, personas)."""
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=GOOD_SPEC_TEXT.replace(
        "**Tier:** Medium", "**Tier:** High"))
    r.add("spec-checker", "SPEC-CHECK 7: GO").add("builder", "BUILD: BLOCKED - x")
    assert machine.run_next(cfg, personas, "7")["question"]["case"] == 3
    return cfg, personas


def test_a_run_waits_for_approve_and_loads_the_approval(high, monkeypatch):
    cfg, personas = high
    in_save, go, taken = threading.Event(), threading.Event(), threading.Event()
    real_save, real_take = state.save, run.take

    def save(cfg_, st):
        if threading.current_thread().name == "approve":  # approve holds answer.flock after its checks
            in_save.set()
            assert go.wait(4)
        real_save(cfg_, st)

    def take(path):
        fd = real_take(path)
        taken.set()
        return fd

    monkeypatch.setattr(state, "save", save)
    monkeypatch.setattr(run, "take", take)
    monkeypatch.setattr(run, "disk_stop", lambda cfg_, item_id: "stop")  # run_locked saves its own load
    monkeypatch.setattr(machine, "run_next", lambda *a: pytest.fail("the run used a load of before the approval"))
    got = {}
    a = threading.Thread(name="approve", target=lambda: got.update(
        approve=machine.approve(cfg, "7", "high", None, Terminal("7\n"), io.StringIO())))
    b = threading.Thread(target=lambda: got.update(run=run_locked_or_error(cfg, personas)))
    a.start()
    assert in_save.wait(4)
    b.start()
    try:
        assert not taken.wait(0.5), "the run took run.lock while approve held answer.flock"
    finally:
        go.set()
    a.join(4)
    b.join(4)
    assert got["approve"][0] is None
    st = got["run"]
    assert [x["kind"] for x in st["approvals"]] == ["high"]  # the load after the take
    assert (st["status"], st["question"]["case"]) == ("waiting", 2)
    assert [x["kind"] for x in state.load(cfg, "7")["approvals"]] == ["high"]
    assert run.holder(run.lock_path(cfg, "7")) is None


def run_locked_or_error(cfg, personas):
    try:
        return run.run_locked(cfg, personas, "7")
    except BaseException as e:  # shown by the assertions of the test, not lost in the thread
        return {"error": repr(e)}


def test_approve_refuses_when_a_run_holds_the_lock_first(high):
    cfg, _ = high
    path = run.lock_path(cfg, "7")
    fd = run.take_item(cfg, "7")
    try:
        assert machine.approve(cfg, "7", "high", None, Terminal("7\n"), io.StringIO()) == (
            "a run is active: approve when it stops", None)
    finally:
        run.release(path, fd)
    assert state.load(cfg, "7")["approvals"] == []


def test_run_next_foreground_unknown_id_is_the_same_usage_error(tmp_path, capsys):
    from wb_fakes import make_cfg

    cfg, personas = make_cfg(tmp_path)
    try:
        code = main(["run-next", "999", "--foreground"], cfg=cfg, personas=personas)
    except SystemExit as e:
        code = e.code
    assert code == 2
    path = state.item_dir(cfg, "999") / "state.json"
    assert capsys.readouterr().err.strip() == f"wb: no state of item 999: {path}"
    assert not state.item_dir(cfg, "999").exists()


def test_a_holder_of_answer_flock_waits_for_approve_merge(tmp_path, monkeypatch):
    """approve merge saves under answer.flock, so another holder waits for the save."""
    from wb_fakes import HEAD

    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", "SPEC-CHECK 7: GO").add("builder", "BUILD: READY " + HEAD).add("reviewer", "REVIEW: CLOSE")
    r.add("second-reviewer", "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)")
    assert machine.run_next(cfg, personas, "7")["status"] == "ready"
    in_save, go = threading.Event(), threading.Event()
    real_save = state.save

    def save(cfg_, st):
        if threading.current_thread().name == "approve":  # approve holds answer.flock after its checks
            in_save.set()
            assert go.wait(4)
        real_save(cfg_, st)

    monkeypatch.setattr(state, "save", save)
    got = {}
    a = threading.Thread(name="approve", target=lambda: got.update(
        approve=machine.approve(cfg, "7", "merge", None, Terminal("7\n"), io.StringIO())))
    a.start()
    try:
        assert in_save.wait(4)
        # another open file of answer.flock: its flock conflicts with approve's in this process too
        fd = os.open(state.item_dir(cfg, "7") / "answer.flock", os.O_RDWR)
        try:
            try:
                state.lock_fd(fd, wait=False)
            except (BlockingIOError, PermissionError):  # held
                got["took"] = False
            else:  # an error of the unlock goes up and fails the test
                got["took"] = True
                state.unlock_fd(fd)
        finally:
            os.close(fd)  # ends a flock that the take got
    finally:
        go.set()
    a.join(4)
    assert got["took"] is False, "another holder took answer.flock while approve merge held it"
    assert got["approve"][0] is None
    with state.answer_lock(cfg, "7"):  # the take with a wait, after the save
        got["other"] = state.load(cfg, "7")
    assert [x["kind"] for x in got["other"]["approvals"]] == ["merge"]  # its load is after the save


def _watch_run_flock(monkeypatch):
    """Patch os.open and os.close: returns (the fds of run.flock that os.open gave, the fds that os.close closed)."""
    opened, closed, real_open, real_close = [], [], os.open, os.close

    def open_(path, *a, **k):
        fd = real_open(path, *a, **k)
        if str(path).endswith("run.flock"):
            opened.append(fd)
        return fd

    def close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", open_)
    monkeypatch.setattr(os, "close", close)
    return opened, closed


def test_approve_closes_run_flock_when_its_lock_raises_an_uncaught_exception(high, monkeypatch):
    """a KeyboardInterrupt in the take of run.flock does not leak its fd."""
    cfg, _ = high
    opened, closed = _watch_run_flock(monkeypatch)
    real_lock = state.lock_fd

    def lock_fd(fd, wait=True):
        if not wait:  # the take of run.flock; answer_lock waits
            raise KeyboardInterrupt
        real_lock(fd, wait)

    monkeypatch.setattr(state, "lock_fd", lock_fd)
    with pytest.raises(KeyboardInterrupt):
        machine.approve(cfg, "7", "high", None, Terminal("7\n"), io.StringIO())
    assert len(opened) == 1 and opened[0] in closed
    assert state.load(cfg, "7")["approvals"] == []


def test_approve_closes_run_flock_when_its_unlock_raises(high, monkeypatch):
    """an OSError in the unlock of run.flock passes on as it is, after the close of its fd."""
    cfg, _ = high
    opened, closed = _watch_run_flock(monkeypatch)
    real_unlock, calls = state.unlock_fd, []

    def unlock_fd(fd):
        calls.extend([fd] if fd in opened else [])  # wait_end unlocks events.flock first, with run.flock held
        if calls == [fd]:  # the unlock of run.flock runs before the unlock of answer_lock
            raise OSError("unlock failed")
        real_unlock(fd)

    monkeypatch.setattr(state, "unlock_fd", unlock_fd)
    with pytest.raises(OSError, match="unlock failed"):
        machine.approve(cfg, "7", "high", None, Terminal("7\n"), io.StringIO())
    assert len(opened) == 1 and calls[0] == opened[0] and opened[0] in closed
    assert [x["kind"] for x in state.load(cfg, "7")["approvals"]] == ["high"]  # the save came before the unlock


def test_approve_unlocks_run_flock_on_a_refusal_after_the_lock(high, monkeypatch):
    """the unlock of run.flock is in a finally, so a refusal after the lock unlocks too (a
    no-op on POSIX, the release on Windows)."""
    cfg, _ = high
    opened, closed = _watch_run_flock(monkeypatch)
    real_unlock, calls = state.unlock_fd, []
    monkeypatch.setattr(state, "unlock_fd", lambda fd: (calls.append(fd), real_unlock(fd)))

    class Intake(Terminal):
        def readline(self):
            st = state.load(cfg, "7")
            st["work"]["url"] = "https://github.com/example/other.git"
            state.save(cfg, st)
            return super().readline()

    assert machine.approve(cfg, "7", "high", None, Intake("7\n"), io.StringIO()) == (
        "the item changed since the prompt: run wb approve again", None)
    assert len(opened) == 1 and opened[0] in calls and opened[0] in closed


def _fake_lock(monkeypatch, errs: list[OSError], platform: str = "win32"):
    """sys.platform and a lock_fd that raises errs in turn, then takes the lock; a call past the limit fails, so a
    retry with no end fails and never hangs. Returns the lists of the lock and the unlock calls."""
    calls, unlocks = [], []

    def lock_fd(fd, wait=True):
        calls.append(wait)
        assert len(calls) <= len(errs) + 1, "too many calls of lock_fd"
        if len(calls) <= len(errs):
            raise errs[len(calls) - 1]

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(state, "lock_fd", lock_fd)
    monkeypatch.setattr(state, "unlock_fd", unlocks.append)  # the real one imports msvcrt
    return calls, unlocks


def test_answer_lock_on_windows_retries_a_deadlock_until_the_lock_is_taken(tmp_path, monkeypatch):
    """on Windows LK_LOCK gives up after 10 tries with EDEADLK; answer_lock tries again."""
    cfg, _, _ = start(tmp_path, monkeypatch)
    calls, unlocks = _fake_lock(monkeypatch, [OSError(errno.EDEADLK, "Resource deadlock avoided")] * 12)
    body = []
    with state.answer_lock(cfg, "7"):
        body.append(len(unlocks))
    assert body == [0] and calls == [True] * 13 and len(unlocks) == 1


def test_answer_lock_on_windows_raises_a_usage_error_for_another_lock_error(tmp_path, monkeypatch):
    """only EDEADLK is a retry; another OSError is the usage error of today."""
    cfg, _, _ = start(tmp_path, monkeypatch)
    calls, unlocks = _fake_lock(monkeypatch, [OSError(errno.EBADF, "Bad file descriptor")] * 3)
    with pytest.raises(UsageError, match="^cannot lock the answers of item 7: "):
        with state.answer_lock(cfg, "7"):
            pytest.fail("the body ran without the lock")
    assert calls == [True] and unlocks == []


def test_answer_lock_off_windows_raises_a_usage_error_for_a_deadlock(tmp_path, monkeypatch):
    """the retry is for Windows only; off Windows an EDEADLK stays the usage error."""
    cfg, _, _ = start(tmp_path, monkeypatch)
    calls, unlocks = _fake_lock(monkeypatch, [OSError(errno.EDEADLK, "Resource deadlock avoided")] * 3, "linux")
    with pytest.raises(UsageError, match="^cannot lock the answers of item 7: "):
        with state.answer_lock(cfg, "7"):
            pytest.fail("the body ran without the lock")
    assert calls == [True] and unlocks == []
