"""a run outlives the ssh link. `wb run-next <id>` starts
the run detached, with its log in the item folder, and returns. A lock file
with the PID refuses a second run. A lock with a dead PID: the open step ends
FAILED (interrupted), the work folder goes back to the head before the step,
and the step runs 1 time again. run-next makes the work folder.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from runner import UsageError
from runner.step import _utc
from wb import guard, intake, machine, push, run, state, tracker
from wb.cli import main
from wb_fakes import HEAD, SPEC, Replies, git, make_cfg, start

GO = "SPEC-CHECK 7: GO"
READY = "BUILD: READY " + HEAD
CLOSE = "REVIEW: CLOSE"
CR_CLEAN = "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"


@pytest.fixture
def item(tmp_path, monkeypatch):
    return start(tmp_path, monkeypatch)


@pytest.fixture
def spawned(monkeypatch):
    calls = []
    monkeypatch.setattr(run, "spawn", lambda argv, log: calls.append((argv, log)))
    return calls


def dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def write_lock(cfg, pid, token):
    path = run.lock_path(cfg, "7")
    path.write_text(json.dumps({"pid": pid, "token": token, "start": _utc()}), encoding="utf-8")
    return path


def test_run_next_starts_a_detached_run_and_returns(item, spawned, capsys):
    cfg, personas, r = item
    assert main(["run-next", "7"], cfg=cfg, personas=personas) == 0
    log = state.item_dir(cfg, "7") / "run.log"
    assert capsys.readouterr().out.splitlines()[-1] == f"WB: STARTED 7 - log {log}"
    assert spawned == [([sys.executable, "-m", "wb", "run-next", "7", "--foreground"], log)]
    assert r.calls == [] and not run.lock_path(cfg, "7").exists()


def test_the_spawn_detaches_the_child_with_its_log(tmp_path):
    log = tmp_path / "item" / "run.log"
    child = ("import os, sys, time\n"
             "print('stdin', repr(sys.stdin.read()))\n"
             "print('session', os.getsid(0) if hasattr(os, 'getsid') else None)\n"
             "time.sleep(1)\n"
             "print('end')\n")
    t = time.monotonic()
    p = run.spawn([sys.executable, "-c", child], log)
    assert time.monotonic() - t < 1  # it returns at once, the child goes on
    assert p.wait(timeout=60) == 0
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "stdin ''" and lines[-1] == "end"
    if hasattr(os, "getsid"):  # a new session: the hangup of the ssh link does not reach it
        assert int(lines[1].split()[1]) == p.pid != os.getsid(0)


def test_a_live_lock_refuses_a_second_run(item, spawned, capsys):
    cfg, personas, r = item
    write_lock(cfg, os.getpid(), run.start_token(os.getpid()))
    for argv in (["run-next", "7"], ["run-next", "7", "--foreground"]):
        assert main(argv, cfg=cfg, personas=personas) == 1
        assert capsys.readouterr().out.splitlines()[-1] == f"WB: RUN REFUSE 7 - a run is going (pid {os.getpid()})"
    assert spawned == [] and r.calls == []


def test_the_lock_names_the_run_and_is_released(item, monkeypatch):
    cfg, personas, r = item
    seen = []
    inner = machine.run_step

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        seen.append((run.holder(run.lock_path(cfg_, "7")), state.load(cfg_, "7")["open_step"]))
        return inner(folder, prompt, timeout, runner, out, cfg=cfg)

    cfg_ = cfg
    monkeypatch.setattr(machine, "run_step", step)
    r.add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    st = run.run_locked(cfg, personas, "7")
    assert st["status"] == "waiting" and st["open_step"] is None
    ((pid, open_step),) = seen
    assert pid == os.getpid()
    assert (open_step["n"], open_step["role"], open_step["head_before"]) == (1, "spec-checker",
                                                                             st["steps"][0]["head_before"])
    assert not run.lock_path(cfg, "7").exists()


def test_the_lock_is_released_when_the_run_fails(item):
    cfg, personas, _ = item
    personas["roles"]["spec-checker"]["runner"] = "no-such-runner"
    with pytest.raises(UsageError):
        run.run_locked(cfg, personas, "7")
    assert not run.lock_path(cfg, "7").exists()


class Died(BaseException):
    """The host dies in the middle of a step."""


def interrupted_build(cfg, personas, r, monkeypatch):
    """A run that died in its build step, after the builder made a commit and a file."""
    work = Path(cfg["work"]["home"]) / "7"
    before = machine.head(work)
    inner = machine.run_step

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        if runner == "fake-builder":
            git(work, "commit", "-q", "--allow-empty", "-m", "half a build")
            (work / "half.txt").write_text("x\n", encoding="utf-8")
            raise Died()
        return inner(folder, prompt, timeout, runner, out, cfg=cfg)

    monkeypatch.setattr(machine, "run_step", step)
    r.add("spec-checker", GO)
    with pytest.raises(Died):
        machine.run_next(cfg, personas, "7")
    monkeypatch.setattr(machine, "run_step", inner)
    st = state.load(cfg, "7")
    assert (st["stage"], st["open_step"]["role"], st["open_step"]["head_before"]) == ("build", "builder", before)
    assert machine.head(work) != before
    write_lock(cfg, dead_pid(), "a-dead-run")
    return work, before


def test_a_dead_pid_gives_1_retry_from_the_old_head(item, capsys, monkeypatch):
    cfg, personas, r = item
    work, before = interrupted_build(cfg, personas, r, monkeypatch)
    seen = []
    inner = machine.run_step

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        seen.append((machine.head(folder), (Path(folder) / "half.txt").exists()))
        return inner(folder, prompt, timeout, runner, out, cfg=cfg)

    monkeypatch.setattr(machine, "run_step", step)
    r.add("builder", READY).add("reviewer", CLOSE).add("second-reviewer", CR_CLEAN)
    assert main(["run-next", "7", "--foreground"], cfg=cfg, personas=personas) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "WB: READY 7"
    st = state.load(cfg, "7")
    gone = st["steps"][1]
    assert (gone["n"], gone["role"], gone["status"], gone["reason"]) == (2, "builder", "FAILED", "interrupted")
    assert gone["usd"] is None and gone["head_after"] == before
    assert st["not_verified"] == ["step 2: interrupted: its dollars and time are not known"]
    assert [s["role"] for s in st["steps"]] == ["spec-checker", "builder", "builder", "second-reviewer", "reviewer"]
    assert seen[0] == (before, False)  # the retry starts from the old head, with the half build gone
    assert not run.lock_path(cfg, "7").exists()


def test_a_dead_pid_and_a_retry_that_fails_waits(item, monkeypatch):
    cfg, personas, r = item
    interrupted_build(cfg, personas, r, monkeypatch)
    r.add("builder", "no last line")
    st = run.run_locked(cfg, personas, "7")
    assert (st["stage"], st["status"], st["question"]["case"]) == ("build", "waiting", 2)
    assert [s["status"] for s in st["steps"][1:]] == ["FAILED", "INVALID"]


def test_a_dead_run_with_no_open_step_only_clears_the_lock(item):
    cfg, personas, r = item
    write_lock(cfg, dead_pid(), "a-dead-run")
    r.add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    st = run.run_locked(cfg, personas, "7")
    assert [s["status"] for s in st["steps"]] == ["OK"] and st["not_verified"] == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the start token is read from /proc")
def test_a_reused_pid_does_not_hold_the_lock(item):
    cfg, _, _ = item
    path = write_lock(cfg, os.getpid(), "another-boot:1")
    assert run.holder(path) is None
    write_lock(cfg, os.getpid(), run.start_token(os.getpid()))
    assert run.holder(path) == os.getpid()


# --- an OS lock on run.flock for the whole run ---

def test_a_held_os_lock_refuses_a_second_take(item, monkeypatch):
    cfg, _, _ = item
    path = run.lock_path(cfg, "7")
    fd = run.take(path)
    try:
        before = path.read_bytes()
        monkeypatch.setattr(run, "holder", lambda p: None)  # as if run.lock named a dead run
        with pytest.raises(run.Busy):
            run.take(path)
        assert path.read_bytes() == before
    finally:
        run.release(path, fd)
    assert not path.exists() and path.with_name("run.flock").exists()
    run.release(path, run.take(path))  # free again after the release


def flock_handles(monkeypatch):
    """The handles of run.flock that os.open gives, and each handle that os.close gets."""
    seen = {"opened": [], "closed": []}
    real_open, real_close = os.open, os.close

    def opens(file, *a, **kw):
        fd = real_open(file, *a, **kw)
        if Path(file).name == "run.flock":
            seen["opened"].append(fd)
        return fd

    def closes(fd):
        seen["closed"].append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", opens)
    monkeypatch.setattr(os, "close", closes)
    return seen


def test_a_refusal_by_the_held_os_lock_closes_its_handle(item, monkeypatch):
    """the close at the refusal of the OS lock."""
    cfg, _, _ = item
    path = run.lock_path(cfg, "7")
    fd = run.take(path)
    try:
        seen = flock_handles(monkeypatch)
        with pytest.raises(run.Busy):
            run.take(path)
        monkeypatch.undo()
        assert len(seen["opened"]) == 1 and seen["opened"] == seen["closed"]
    finally:
        run.release(path, fd)


def test_a_refusal_by_a_live_run_lock_closes_its_handle(item, monkeypatch):
    """the close at the refusal of a live run.lock, with the OS lock free."""
    cfg, _, _ = item
    write_lock(cfg, os.getpid(), run.start_token(os.getpid()))
    seen = flock_handles(monkeypatch)
    with pytest.raises(run.Busy):
        run.take(run.lock_path(cfg, "7"))
    monkeypatch.undo()
    assert len(seen["opened"]) == 1 and seen["opened"] == seen["closed"]


def test_a_held_os_lock_with_no_run_lock_refuses_with_no_pid(item, capsys):
    """before run.lock is written, the refusal names no pid."""
    cfg, personas, r = item
    assert str(run.Busy(None)) == "a run is going" and str(run.Busy(5)) == "a run is going (pid 5)"
    path = run.lock_path(cfg, "7")
    fd = run.take(path)
    path.unlink()  # the OS lock is held, run.lock is not written yet
    try:
        assert main(["run-next", "7", "--foreground"], cfg=cfg, personas=personas) == 1
    finally:
        run.release(path, fd)
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "WB: RUN REFUSE 7 - a run is going" and "None" not in out and r.calls == []


# Child 1 reads the dead lock first and returns only after child 0 has tried: with no OS lock both replace it.
CHILD = """
import sys, time
from pathlib import Path
from wb import run
path, me = Path(sys.argv[1]), sys.argv[2]
mark = lambda name: (path.parent / name).write_text("x")
def until(name):
    end = time.monotonic() + 30
    while not (path.parent / name).exists() and time.monotonic() < end:
        time.sleep(0.01)
real = run.holder
def holder(p):
    pid = real(p)
    mark("read1")
    until("tried0")
    return pid
if me == "1":
    run.holder = holder
else:
    until("read1")
try:
    run.take(path)
    print("took", flush=True)
except run.Busy:
    print("busy", flush=True)
if me == "0":
    mark("tried0")
until("end")
"""


def test_2_processes_on_1_dead_lock_take_it_once(item):
    cfg, _, _ = item
    path = write_lock(cfg, dead_pid(), "a-dead-run")
    kids = [subprocess.Popen([sys.executable, "-c", CHILD, str(path), me], cwd=run.ROOT, stdout=subprocess.PIPE,
                             text=True) for me in ("0", "1")]
    try:
        said = [k.stdout.readline().strip() for k in kids]  # both have tried while the taker still holds it
    finally:
        (path.parent / "end").write_text("x")
        for k in kids:
            k.communicate(timeout=60)
    assert sorted(said) == ["busy", "took"]


# --- a run that stops with an error waits ---

def test_a_run_that_stops_with_an_error_waits(item, monkeypatch, capsys):
    cfg, personas, r = item

    def broken(*a):
        raise UsageError("the hidden error text")

    monkeypatch.setattr(machine, "recover", broken)
    assert main(["run-next", "7", "--foreground"], cfg=cfg, personas=personas) == 2
    assert "the hidden error text" in capsys.readouterr().err  # the error goes on as before
    st = state.load(cfg, "7")
    assert (st["status"], st["question"]["case"]) == ("waiting", 2) and r.calls == []
    log = str(run.log_path(cfg, "7"))
    assert st["question"]["text"] == f"The run stopped with UsageError; the log is {log}."
    (comment,) = tracker.make(cfg).get("7")["comments"]
    assert "UsageError" in comment["text"] and log in comment["text"] and "hidden" not in comment["text"]
    assert not run.lock_path(cfg, "7").exists()


def test_an_error_after_a_saved_wait_keeps_that_wait(item, monkeypatch):
    cfg, personas, _ = item

    def waits_then_fails(cfg, personas, item_id):
        st = state.load(cfg, item_id)
        machine.wait(cfg, tracker.make(cfg), st, 2, "the first question")
        state.save(cfg, st)
        raise UsageError("after the wait")

    monkeypatch.setattr(machine, "run_next", waits_then_fails)
    with pytest.raises(UsageError, match="after the wait"):
        run.run_locked(cfg, personas, "7")
    assert state.load(cfg, "7")["question"]["text"] == "the first question"


def test_a_failed_wait_does_not_mask_the_error(item, monkeypatch):
    cfg, personas, _ = item

    def no_disk(*a, **kw):
        raise OSError("the disk is full")

    def broken(*a):
        monkeypatch.setattr(state, "save", no_disk)  # the save of the wait is the first write of stopped
        raise UsageError("the first error")

    monkeypatch.setattr(machine, "recover", broken)
    with pytest.raises(UsageError, match="the first error") as e:
        run.run_locked(cfg, personas, "7")
    assert e.value.__notes__ == ["the wait after it failed too: OSError"]
    assert state.load(cfg, "7")["status"] == "running" and not run.lock_path(cfg, "7").exists()


def test_a_failed_save_of_the_stop_makes_no_tracker_change(item, monkeypatch):
    """stopped saves the wait first; a failed save leaves the tracker as it was."""
    cfg, personas, _ = item
    file = state.item_dir(cfg, "7") / "tracker.json"
    seen = {}

    def no_disk(*a, **kw):
        raise OSError("the disk is full")

    def broken(*a):
        seen["tracker"] = file.read_bytes()
        monkeypatch.setattr(state, "save", no_disk)  # after the saves of run_next: the save of stopped fails
        raise UsageError("the first error")

    monkeypatch.setattr(machine, "recover", broken)
    with pytest.raises(UsageError, match="the first error") as e:
        run.run_locked(cfg, personas, "7")
    assert e.value.__notes__ == ["the wait after it failed too: OSError"]
    assert file.read_bytes() == seen["tracker"] and state.load(cfg, "7")["status"] == "running"


def test_a_failed_tracker_comment_after_the_save_keeps_the_wait(item, monkeypatch):
    """the wait is on disk before the tracker write that fails."""
    cfg, personas, _ = item

    def broken(*a):
        raise UsageError("the first error")

    def no_tracker(*a, **kw):
        raise OSError("the tracker is down")

    monkeypatch.setattr(machine, "recover", broken)
    monkeypatch.setattr(tracker.LocalTracker, "comment", no_tracker)
    with pytest.raises(UsageError, match="the first error") as e:
        run.run_locked(cfg, personas, "7")
    assert e.value.__notes__ == ["the wait after it failed too: OSError"]
    st = state.load(cfg, "7")
    assert (st["status"], st["question"]["case"]) == ("waiting", 2)


@pytest.mark.parametrize("content", ["", "{not json", "[]", '{"pid": "1"}', '{"token": "x"}'])
def test_a_broken_lock_is_replaced(item, content):
    cfg, personas, r = item
    run.lock_path(cfg, "7").write_text(content, encoding="utf-8")
    r.add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    assert run.run_locked(cfg, personas, "7")["status"] == "waiting"


# --- run-next makes the work folder ---

@pytest.fixture
def code_clone(tmp_path, monkeypatch):
    """A code clone whose origin is a bare repo with 1 commit on main, and a git identity."""
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("base\n", encoding="utf-8")
    git(seed, "add", "README.md")
    git(seed, "commit", "-q", "-m", "base")
    bare = tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    clone = tmp_path / "code"
    git(tmp_path, "clone", "-q", str(bare), str(clone))
    git(clone, "config", "user.name", "Code Clone")
    git(clone, "config", "user.email", "clone@example.invalid")
    monkeypatch.setattr(run, "ROOT", clone)
    return clone, bare, git(seed, "rev-parse", "HEAD")


def test_run_next_makes_the_work_folder(tmp_path, monkeypatch, code_clone):
    _, bare, base = code_clone
    cfg, personas = make_cfg(tmp_path)
    assert intake.intake(cfg, str(SPEC), "7") == []
    r = Replies(monkeypatch, cfg).add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    st = run.run_locked(cfg, personas, "7")
    work = Path(cfg["work"]["home"]) / "7"
    assert st["status"] == "waiting" and r.roles() == ["spec-checker"]
    assert git(work, "rev-parse", "--abbrev-ref", "HEAD") == "feature/7"
    assert git(work, "rev-parse", "HEAD") == base == git(work, "rev-parse", "origin/main")
    assert git(work, "remote", "get-url", "origin") == str(bare)
    assert (git(work, "config", "--local", "user.name"), git(work, "config", "--local", "user.email")) == (
        "Code Clone", "clone@example.invalid")


def test_a_lost_work_folder_starts_from_the_branch_on_the_origin(tmp_path, monkeypatch, code_clone):
    """the push after a new clone is a fast-forward."""
    clone, bare, base = code_clone
    git(clone, "checkout", "-q", "-b", "feature/7")
    git(clone, "commit", "-q", "--allow-empty", "-m", "the build before the folder was lost")
    git(clone, "push", "-q", "origin", "feature/7")
    ahead = git(clone, "rev-parse", "HEAD")
    cfg, _ = make_cfg(tmp_path)
    assert intake.intake(cfg, str(SPEC), "7") == []
    run.make_work_folder(state.load(cfg, "7"))
    work = Path(cfg["work"]["home"]) / "7"
    assert git(work, "rev-parse", "HEAD") == ahead != base and git(work, "rev-parse", "origin/main") == base
    assert git(work, "rev-parse", "--abbrev-ref", "HEAD") == "feature/7"
    assert machine.guard.check_git(work) is None  # the upstream keys of the checkout are keys of a clone
    git(work, "commit", "-q", "--allow-empty", "-m", "a new commit")
    git(work, "push", "-q", str(bare), "feature/7")  # no force
    assert git(bare, "rev-parse", "refs/heads/feature/7") == git(work, "rev-parse", "HEAD")


def test_a_failed_clone_leaves_no_work_folder(tmp_path, monkeypatch, code_clone, capsys):
    clone, _, _ = code_clone
    git(clone, "remote", "set-url", "origin", str(tmp_path / "no-such-repo.git"))
    cfg, personas = make_cfg(tmp_path)
    assert intake.intake(cfg, str(SPEC), "7") == []
    assert main(["run-next", "7", "--foreground"], cfg=cfg, personas=personas) == 2
    assert "wb: git clone" in capsys.readouterr().err
    assert not (Path(cfg["work"]["home"]) / "7").exists()
    assert not run.lock_path(cfg, "7").exists()


def test_an_existing_work_folder_is_kept(item, code_clone):
    cfg, personas, r = item
    work = Path(cfg["work"]["home"]) / "7"
    head = machine.head(work)
    r.add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    run.run_locked(cfg, personas, "7")
    assert machine.head(work) == head and git(work, "remote", "get-url", "origin").startswith("https://")


# --- the work folder clones work.url of the item ---

@pytest.fixture
def other_repo(tmp_path):
    """A second bare repo with its own commit on main: (bare, base)."""
    seed = tmp_path / "seed-b"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    git(seed, "commit", "-q", "--allow-empty", "-m", "base of b")
    bare = tmp_path / "other.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    return bare, git(seed, "rev-parse", "HEAD")


def with_url(cfg, url):
    """An item after intake whose work.url is url (a local bare repo: [repos] takes GitHub URLs only)."""
    assert intake.intake(cfg, str(SPEC), "7") == []
    st = state.load(cfg, "7")
    st["work"].update(repo="other", url=str(url))
    state.save(cfg, st)


def test_the_work_folder_clones_the_url_of_the_state(tmp_path, monkeypatch, code_clone, other_repo):
    bare, base = other_repo
    cfg, personas = make_cfg(tmp_path)
    with_url(cfg, bare)
    r = Replies(monkeypatch, cfg).add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    st = run.run_locked(cfg, personas, "7")
    work = Path(cfg["work"]["home"]) / "7"
    assert st["status"] == "waiting" and r.roles() == ["spec-checker"]
    assert git(work, "remote", "get-url", "origin") == str(bare) == st["remote"]["url"]
    assert git(work, "rev-parse", "HEAD") == base == st["remote"]["base_sha"]
    assert git(work, "rev-parse", "--abbrev-ref", "HEAD") == "feature/7"
    assert git(work, "config", "--local", "user.name") == "Code Clone"


def test_a_folder_with_another_origin_stops_before_any_step(tmp_path, monkeypatch, code_clone, other_repo, capsys):
    _, a, _ = code_clone
    b, _ = other_repo
    cfg, personas = make_cfg(tmp_path)
    with_url(cfg, b)
    work = Path(cfg["work"]["home"]) / "7"
    git(tmp_path, "clone", "-q", str(a), str(work))
    r = Replies(monkeypatch, cfg)
    assert main(["run-next", "7", "--foreground"], cfg=cfg, personas=personas) == 2
    err = capsys.readouterr().err
    assert err.startswith(f"wb: the work folder {work} has the origin {a}, not the repository of the item {b}")
    st = state.load(cfg, "7")
    assert r.calls == [] and st["steps"] == [] and st["open_step"] is None and "remote" not in st
    assert not run.lock_path(cfg, "7").exists()


def test_a_folder_with_the_origin_of_the_state_is_kept(tmp_path, monkeypatch, code_clone, other_repo):
    b, _ = other_repo
    cfg, personas = make_cfg(tmp_path)
    with_url(cfg, b)
    work = Path(cfg["work"]["home"]) / "7"
    git(tmp_path, "clone", "-q", str(b), str(work))
    git(work, "checkout", "-q", "-b", "feature/7")
    r = Replies(monkeypatch, cfg).add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    assert run.run_locked(cfg, personas, "7")["steps"][0]["role"] == "spec-checker" and r.roles() == ["spec-checker"]


def test_the_origin_check_ignores_an_insteadof_rewrite_of_the_host(tmp_path, monkeypatch, code_clone, other_repo):
    """Code review: get-url gives the rewrite, so a folder cloned from work.url would never match."""
    b, _ = other_repo
    cfg, personas = make_cfg(tmp_path)
    with_url(cfg, b)
    work = Path(cfg["work"]["home"]) / "7"
    git(tmp_path, "clone", "-q", str(b), str(work))
    git(work, "checkout", "-q", "-b", "feature/7")
    git(work, "config", f"url.{b}.insteadOf", "rewritten:")
    git(work, "remote", "set-url", "origin", "rewritten:")
    with pytest.raises(UsageError, match="has the origin rewritten:, not"):
        run.make_work_folder(state.load(cfg, "7"))
    git(work, "remote", "set-url", "origin", str(b))
    git(work, "config", f"url.{tmp_path / 'elsewhere.git'}.insteadOf", str(b))
    run.make_work_folder(state.load(cfg, "7"))  # the configured origin is work.url


def test_an_item_that_does_not_run_starts_no_child(item, spawned, capsys):
    cfg, personas, r = item
    st = state.load(cfg, "7")
    st.update(status="ready", stage="delivery")
    state.save(cfg, st)
    assert main(["run-next", "7"], cfg=cfg, personas=personas) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "WB: READY 7"
    assert spawned == []


def test_a_step_that_does_not_start_leaves_no_open_step(item, tmp_path):
    cfg, personas, _ = item
    cfg["runners"]["fake-spec-checker"]["script"] = str(tmp_path / "no-such-reply.json")
    with pytest.raises(UsageError, match="reply script does not exist"):
        run.run_locked(cfg, personas, "7")
    st = state.load(cfg, "7")
    assert st["open_step"] is None and st["steps"] == []


# --- a low disk stops the item before the work folder ---

@pytest.fixture
def low_tmp(tmp_path, monkeypatch):
    """/tmp is a folder of the test; its free inodes are low while it holds a folder."""
    from wb import scratch

    root = tmp_path / "scratch-root"
    root.mkdir()
    monkeypatch.setattr(scratch, "TMP", root)
    monkeypatch.setattr(scratch, "statfs", lambda p: ((3 if any(root.iterdir()) else 10 ** 9), 10 ** 9)
                        if p == root else (10 ** 9, 10 ** 9))
    return root


def test_disk_low_tmp_with_nothing_to_sweep_waits_before_the_clone(tmp_path, monkeypatch, code_clone, low_tmp,
                                                                   capsys):
    (low_tmp / "claude-1000").mkdir()  # no scratch name: the sweep keeps it
    cfg, personas = make_cfg(tmp_path)
    assert intake.intake(cfg, str(SPEC), "7") == []
    r = Replies(monkeypatch, cfg).add("spec-checker", GO)
    assert main(["run-next", "7", "--foreground"], cfg=cfg, personas=personas) == 0
    text = (f"Item 7 did not start: {low_tmp} has 3 free inodes (the limit is 100000). Run python -m wb scratch"
            " sweep, or delete old scratch folders by hand, then wb answer.")
    assert capsys.readouterr().out.splitlines()[-1] == f"WB: WAITING 7 - case 2: {text}"
    st = state.load(cfg, "7")
    assert (st["status"], st["question"]["case"], st["question"]["text"]) == ("waiting", 2, text)
    assert r.calls == [] and st["steps"] == [] and not (Path(cfg["work"]["home"]) / "7").exists()
    assert text in tracker.make(cfg).get("7")["comments"][-1]["text"]
    assert not run.lock_path(cfg, "7").exists()


@pytest.mark.skipif(not Path(f"/proc/{os.getpid()}").is_dir(), reason="no /proc: the sweep deletes nothing")
def test_disk_low_tmp_with_1_old_scratch_folder_sweeps_and_starts(item, low_tmp, capsys):
    cfg, personas, r = item
    old = low_tmp / "pt7-x"
    old.mkdir()
    os.utime(old, (time.time() - 13 * 3600,) * 2)
    r.add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    st = run.run_locked(cfg, personas, "7")
    assert not old.exists() and f"delete {old}" in capsys.readouterr().out
    assert r.roles() == ["spec-checker"] and st["status"] == "waiting" and "did not start" not in \
        st["question"]["text"]


def test_disk_first_run_missing_work_home_on_a_low_file_system_waits_before_the_clone(item, monkeypatch, low_tmp,
                                                                                         tmp_path):
    from wb import scratch

    cfg, personas, r = item
    parent = tmp_path / "new-disk"
    parent.mkdir()
    work = parent / "work"  # the first run on this host: the clone would make it
    cfg["work"]["home"] = str(work)
    monkeypatch.setattr(scratch, "statfs", lambda p: (10 ** 9, 90) if p == parent else (10 ** 9, 10 ** 9))
    monkeypatch.setattr(run, "make_work_folder", lambda st: pytest.fail("no clone on a low disk"))
    st = run.run_locked(cfg, personas, "7")
    assert st["question"]["text"].startswith(f"Item 7 did not start: {work} has 90 MB free (the limit is 512 MB).")
    assert (st["status"], st["question"]["case"]) == ("waiting", 2) and r.calls == [] and not work.exists()


def test_disk_low_home_waits_with_its_path_and_no_sweep(item, monkeypatch, low_tmp):
    from wb import scratch

    cfg, personas, r = item
    home = Path(cfg["state"]["home"])
    monkeypatch.setattr(scratch, "statfs", lambda p: (10 ** 9, 90) if p == home else (10 ** 9, 10 ** 9))
    monkeypatch.setattr(scratch, "sweep", lambda *a, **k: pytest.fail("no sweep for a home folder"))
    st = run.run_locked(cfg, personas, "7")
    assert st["question"]["text"].startswith(f"Item 7 did not start: {home} has 90 MB free (the limit is 512 MB).")
    assert r.calls == []


# --- clone a work folder over https with the push token ---

def _read_body(handler: BaseHTTPRequestHandler) -> bytes:
    if handler.headers.get("Transfer-Encoding", "").lower() == "chunked":
        chunks = []
        while True:
            size = int(handler.rfile.readline().split(b";", 1)[0].strip(), 16)
            if size == 0:
                handler.rfile.readline()
                return b"".join(chunks)
            chunks.append(handler.rfile.read(size))
            handler.rfile.readline()
    length = int(handler.headers.get("Content-Length") or 0)
    return handler.rfile.read(length) if length else b""


class GitHttpHandler(BaseHTTPRequestHandler):
    """Local git http-backend server that refuses requests without the expected Authorization header."""

    def _handle(self):
        body = _read_body(self)
        auth = self.headers.get("Authorization")
        self.server.requests.append((self.command, self.path, auth))
        if auth != self.server.expected_auth:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="git"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.server.fail_mode == "500":
            data = b"internal error\n"
            self.send_response(500)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.server.fail_mode == "git-err":
            msg = f"ERR {self.server.fail_text}\n".encode("utf-8")
            data = f"{len(msg) + 4:04x}".encode("ascii") + msg
            self.send_response(200)
            self.send_header("Content-Type", "application/x-git-upload-pack-advertisement")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        parsed = urllib.parse.urlsplit(self.path)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "GIT_PROJECT_ROOT": str(self.server.project_root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": parsed.path,
            "QUERY_STRING": parsed.query,
            "REQUEST_METHOD": self.command,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(len(body)),
            "REMOTE_ADDR": "127.0.0.1",
        }
        r = subprocess.run([self.server.backend], input=body, env=env, capture_output=True)
        sep = b"\r\n\r\n" if b"\r\n\r\n" in r.stdout else b"\n\n"
        raw_headers, _, payload = r.stdout.partition(sep)
        status = 200
        headers = []
        for line in raw_headers.decode("latin-1").splitlines():
            key, _, val = line.partition(":")
            if key.lower() == "status":
                status = int(val.strip().split()[0])
            elif key:
                headers.append((key.strip(), val.strip()))
        self.send_response(status)
        for key, val in headers:
            self.send_header(key, val)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _handle
    do_POST = _handle

    def log_message(self, *args):
        pass


@pytest.fixture
def https_remote(tmp_path, monkeypatch, code_clone):
    """A local git http-backend remote that requires the push token, with a fake token file."""
    clone, bare, base = code_clone
    root = tmp_path / "https-remote"
    remote_bare = root / "example" / "widget.git"
    remote_bare.parent.mkdir(parents=True)
    git(tmp_path, "clone", "-q", "--bare", str(bare), str(remote_bare))
    token = "wbtest" + uuid.uuid4().hex  # built at run time: no file holds it
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    tf = tmp_path / "secrets" / "push-token"
    tf.parent.mkdir()
    tf.write_text(token + "\n", encoding="utf-8")
    os.chmod(tf, 0o600)
    backend = str(Path(git(tmp_path, "--exec-path")) / "git-http-backend")
    server = ThreadingHTTPServer(("127.0.0.1", 0), GitHttpHandler)
    server.project_root = root
    server.backend = backend
    server.expected_auth = f"Basic {basic}"
    server.requests = []
    server.fail_mode = None
    server.fail_text = ""
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(push, "GITHUB", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("GIT_SSH_COMMAND", "false")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    cfg, personas = make_cfg(tmp_path)
    cfg["delivery"]["push_token_file"] = str(tf)
    try:
        yield {"cfg": cfg, "personas": personas, "token": token, "basic": basic, "tf": tf, "server": server,
               "clone": clone, "bare": bare, "remote": remote_bare, "base": base}
    finally:
        server.shutdown()
        server.server_close()


def test_a_new_work_folder_is_cloned_over_https_with_the_push_token(https_remote):
    cfg = https_remote["cfg"]
    url = "https://github.com/example/widget.git"
    with_url(cfg, url)
    run.make_work_folder(state.load(cfg, "7"), https_remote["clone"], cfg=cfg)
    work = Path(cfg["work"]["home"]) / "7"
    assert https_remote["server"].requests
    assert all(auth == https_remote["server"].expected_auth for _, _, auth in https_remote["server"].requests)
    assert git(work, "rev-parse", "--abbrev-ref", "HEAD") == "feature/7"
    assert git(work, "rev-parse", "HEAD") == https_remote["base"]
    # the clone has no checkout: the checkout of the item branch after it gives the files
    assert (work / "README.md").read_text(encoding="utf-8") == "base\n"
    assert git(work, "status", "--porcelain") == ""
    assert (git(work, "config", "--local", "user.name"), git(work, "config", "--local", "user.email")) == (
        "Code Clone", "clone@example.invalid")
    assert guard.check_git(work) is None


def test_run_locked_clones_a_github_ssh_work_url_and_code_clone_origin_over_https(https_remote, monkeypatch):
    cfg, personas = https_remote["cfg"], https_remote["personas"]
    ssh_url = "git" + "@github.com:example/widget.git"
    git(https_remote["clone"], "remote", "set-url", "origin", ssh_url)
    assert intake.intake(cfg, str(SPEC), "7") == []
    r = Replies(monkeypatch, cfg).add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    st = run.run_locked(cfg, personas, "7")
    work = Path(cfg["work"]["home"]) / "7"
    assert st["status"] == "waiting" and r.roles() == ["spec-checker"]
    assert https_remote["server"].requests
    assert git(work, "rev-parse", "--abbrev-ref", "HEAD") == "feature/7"
    assert git(work, "rev-parse", "HEAD") == https_remote["base"]
    assert git(work, "config", "--get", "remote.origin.url") == ssh_url


def test_git_env_reads_only_cfg_without_access(https_remote, monkeypatch):
    monkeypatch.setattr(push, "_access", lambda *a, **kw: pytest.fail("git_env must not call _access"))
    env, clean = push.git_env(https_remote["cfg"])
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_0"] == "credential.helper" and env["GIT_CONFIG_VALUE_0"] == ""
    # scoped to the GitHub prefix: git and each helper send the header to no other host
    assert env["GIT_CONFIG_KEY_1"] == f"http.{push.GITHUB}/.extraHeader"
    assert env["GIT_CONFIG_VALUE_1"] == f"Authorization: Basic {https_remote['basic']}"
    cleaned = clean(f"err {https_remote['token']} and {https_remote['basic']}")
    assert https_remote["token"] not in cleaned and https_remote["basic"] not in cleaned and "***" in cleaned


def test_git_env_reads_the_token_file_for_an_empty_token(https_remote):
    env, _ = push.git_env(https_remote["cfg"], token="")
    assert env["GIT_CONFIG_VALUE_1"] == f"Authorization: Basic {https_remote['basic']}"


def test_the_clone_environment_sends_no_authorization_to_a_second_host(https_remote, monkeypatch):
    """A helper that inherits the environment of the clone (an LFS filter, say) and calls a host that is not the
    GitHub prefix sends no Authorization header."""
    cfg = https_remote["cfg"]
    with_url(cfg, "https://github.com/example/widget.git")
    envs = []
    real_run = run.subprocess.run

    def spy(argv, *a, **kw):
        if len(argv) > 1 and argv[1] == "clone":
            envs.append(dict(kw["env"]))
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(run.subprocess, "run", spy)
    run.make_work_folder(state.load(cfg, "7"), https_remote["clone"], cfg=cfg)
    assert len(envs) == 1
    other = ThreadingHTTPServer(("127.0.0.1", 0), GitHttpHandler)
    other.project_root, other.backend = https_remote["server"].project_root, https_remote["server"].backend
    other.expected_auth, other.requests, other.fail_mode, other.fail_text = None, [], None, ""
    thread = threading.Thread(target=other.serve_forever, daemon=True)
    thread.start()
    try:
        r = real_run(["git", "ls-remote", f"http://127.0.0.1:{other.server_port}/example/widget.git"],
                     env=envs[0], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    finally:
        other.shutdown()
        other.server_close()
    assert r.returncode == 0, r.stderr
    assert other.requests and all(auth is None for _, _, auth in other.requests)


@pytest.mark.skipif(sys.platform == "win32", reason="the filter is a POSIX shell script")
def test_no_smudge_filter_of_the_clone_sees_the_token(https_remote, monkeypatch, tmp_path):
    cfg, token, basic = https_remote["cfg"], https_remote["token"], https_remote["basic"]
    seed = tmp_path / "filter-seed"
    git(tmp_path, "clone", "-q", str(https_remote["remote"]), str(seed))
    (seed / ".gitattributes").write_text("*.dat filter=wbspy\n", encoding="utf-8")
    (seed / "a.dat").write_text("data\n", encoding="utf-8")
    git(seed, "add", ".gitattributes", "a.dat")
    git(seed, "commit", "-q", "-m", "a filtered file")
    git(seed, "push", "-q", "origin", "HEAD:main")
    log = tmp_path / "smudge.log"
    script = tmp_path / "smudge.sh"
    script.write_text(f"#!/bin/sh\nenv >> '{log}'\nexec cat\n", encoding="utf-8")
    os.chmod(script, 0o755)
    gcfg = tmp_path / "filter.gitconfig"
    git(tmp_path, "config", "--file", str(gcfg), "filter.wbspy.smudge", f"'{script}'")
    git(tmp_path, "config", "--file", str(gcfg), "filter.wbspy.clean", "cat")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gcfg))
    with_url(cfg, "https://github.com/example/widget.git")
    run.make_work_folder(state.load(cfg, "7"), https_remote["clone"], cfg=cfg)
    work = Path(cfg["work"]["home"]) / "7"
    assert (work / "a.dat").read_text(encoding="utf-8") == "data\n"
    text = log.read_text(encoding="utf-8")  # the filter ran
    assert token not in text and basic not in text and "GIT_CONFIG_VALUE_1" not in text


@pytest.mark.parametrize("url", ["git" + "@github.com:example/widget.git", "https://github.com/example/widget.git"])
def test_the_token_stays_out_of_args_config_and_later_git_calls(https_remote, monkeypatch, url):
    cfg, token, basic = https_remote["cfg"], https_remote["token"], https_remote["basic"]
    with_url(cfg, url)
    seen, stdins = [], []
    real_run = run.subprocess.run

    def spy(argv, *a, **kw):
        seen.append((list(argv), dict(kw.get("env") or {}), kw.get("timeout")))
        stdins.append(kw.get("stdin"))
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(run.subprocess, "run", spy)
    run.make_work_folder(state.load(cfg, "7"), https_remote["clone"], cfg=cfg)
    work = Path(cfg["work"]["home"]) / "7"
    clones = [c for c in seen if len(c[0]) > 1 and c[0][1] == "clone"]
    others = [c for c in seen if not (len(c[0]) > 1 and c[0][1] == "clone")]
    assert len(clones) == 1 and others
    assert clones[0][2] == 600
    assert stdins[seen.index(clones[0])] is subprocess.DEVNULL
    assert "--no-checkout" in clones[0][0]  # no smudge filter runs with the token environment
    assert clones[0][1].get("GIT_CONFIG_VALUE_1") == f"Authorization: Basic {basic}"
    for argv, _, _ in seen:
        assert not any(token in a or basic in a for a in argv), argv
    for argv, env, _ in others:
        assert not any(k.startswith("GIT_CONFIG_") for k in env), argv
        assert not any(token in str(v) or basic in str(v) for v in env.values()), argv
    config_text = (work / ".git" / "config").read_text(encoding="utf-8")
    assert token not in config_text and basic not in config_text
    assert git(work, "config", "--get", "remote.origin.url") == url
    assert guard.check_git(work) is None


def test_a_failed_https_clone_cleans_the_token_from_the_error_and_deletes_the_folder(https_remote):
    cfg, token, basic = https_remote["cfg"], https_remote["token"], https_remote["basic"]
    https_remote["server"].fail_mode = "git-err"
    https_remote["server"].fail_text = f"boom {token} {basic}"
    with_url(cfg, "https://github.com/example/widget.git")
    with pytest.raises(UsageError) as exc:
        run.make_work_folder(state.load(cfg, "7"), https_remote["clone"], cfg=cfg)
    msg = str(exc.value)
    assert msg.startswith("git clone failed: ") and "***" in msg
    assert token not in msg and basic not in msg
    assert not (Path(cfg["work"]["home"]) / "7").exists()


@pytest.mark.parametrize("kind", ["timeout", "oserror"])
def test_a_clone_timeout_or_oserror_gives_a_cleaned_usage_error_and_deletes_the_folder(https_remote, monkeypatch, kind):
    cfg, token, basic = https_remote["cfg"], https_remote["token"], https_remote["basic"]
    with_url(cfg, "https://github.com/example/widget.git")
    work = Path(cfg["work"]["home"]) / "7"
    real_run = run.subprocess.run

    def fail_clone(argv, *a, **kw):
        if len(argv) > 1 and argv[1] == "clone":
            (work / ".git").mkdir(parents=True, exist_ok=True)
            if kind == "timeout":
                raise subprocess.TimeoutExpired(["git", "clone", token, basic], 600)
            raise OSError(f"cannot exec {token} {basic}")
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(run.subprocess, "run", fail_clone)
    with pytest.raises(UsageError) as exc:
        run.make_work_folder(state.load(cfg, "7"), https_remote["clone"], cfg=cfg)
    msg = str(exc.value)
    assert msg.startswith("git clone did not run: ") and "***" in msg
    assert token not in msg and basic not in msg
    assert not work.exists()


@pytest.mark.parametrize("setting", ["missing", ""])
@pytest.mark.parametrize("github_url", [False, True])
def test_no_push_token_file_clones_without_token(tmp_path, monkeypatch, code_clone, other_repo, setting, github_url):
    clone, _, _ = code_clone
    bare, base = other_repo
    cfg, _ = make_cfg(tmp_path)
    if setting == "missing":
        cfg["delivery"].pop("push_token_file", None)
    else:
        cfg["delivery"]["push_token_file"] = ""
    url = "https://github.com/example/widget.git" if github_url else str(bare)
    if github_url:
        # Rewrite the GitHub URL to the local bare repo via global config: no live call.
        gcfg = tmp_path / "gitconfig"
        gcfg.write_text(f'[url "{bare.as_posix()}"]\n\tinsteadOf = {url}\n', encoding="utf-8")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gcfg))
    with_url(cfg, url)
    monkeypatch.setattr(push, "git_env", lambda *a, **kw: pytest.fail("no push_token_file must not call git_env"))
    seen = []
    real_run = run.subprocess.run

    def spy(argv, *a, **kw):
        seen.append((list(argv), kw.get("env")))
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(run.subprocess, "run", spy)
    run.make_work_folder(state.load(cfg, "7"), clone, cfg=cfg)
    calls = list(seen)
    work = Path(cfg["work"]["home"]) / "7"
    assert git(work, "rev-parse", "HEAD") == base
    assert git(work, "rev-parse", "--abbrev-ref", "HEAD") == "feature/7"
    assert git(work, "config", "--get", "remote.origin.url") == url
    assert calls and all(env is None for _, env in calls)


def test_local_path_url_clones_without_token_even_with_push_token_file(https_remote, monkeypatch, other_repo):
    bare, base = other_repo
    cfg = https_remote["cfg"]
    with_url(cfg, bare)
    monkeypatch.setattr(push, "git_env", lambda *a, **kw: pytest.fail("local path must not call git_env"))
    seen = []
    real_run = run.subprocess.run

    def spy(argv, *a, **kw):
        seen.append((list(argv), kw.get("env")))
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(run.subprocess, "run", spy)
    run.make_work_folder(state.load(cfg, "7"), https_remote["clone"], cfg=cfg)
    calls = list(seen)
    work = Path(cfg["work"]["home"]) / "7"
    assert git(work, "rev-parse", "HEAD") == base
    assert git(work, "config", "--get", "remote.origin.url") == str(bare)
    assert calls and all(env is None for _, env in calls)


def test_existing_folder_with_wrong_origin_stops_with_same_text_when_cfg_is_given(https_remote, monkeypatch, other_repo):
    b, _ = other_repo
    cfg = https_remote["cfg"]
    url = "https://github.com/example/widget.git"
    with_url(cfg, url)
    work = Path(cfg["work"]["home"]) / "7"
    git(work.parent.parent, "clone", "-q", str(b), str(work))
    monkeypatch.setattr(push, "git_env", lambda *a, **kw: pytest.fail("existing folder must not read the token"))
    with pytest.raises(UsageError) as exc:
        run.make_work_folder(state.load(cfg, "7"), https_remote["clone"], cfg=cfg)
    assert str(exc.value) == (f"the work folder {work} has the origin {b}, not the repository of the item {url};"
                              " the owner deletes the folder by hand")


def test_a_failed_https_clone_500_deletes_the_folder(https_remote):
    cfg = https_remote["cfg"]
    https_remote["server"].fail_mode = "500"
    with_url(cfg, "https://github.com/example/widget.git")
    with pytest.raises(UsageError, match="^git clone failed: "):
        run.make_work_folder(state.load(cfg, "7"), https_remote["clone"], cfg=cfg)
    assert not (Path(cfg["work"]["home"]) / "7").exists()


@pytest.mark.parametrize("case,want", [
    ("mode", "must have mode 0600"),
    ("empty", "is empty"),
    ("missing", "cannot read"),
])
def test_a_bad_push_token_file_stops_the_clone_with_push_error_and_no_token(https_remote, monkeypatch, case, want):
    if case == "mode" and sys.platform == "win32":
        pytest.skip("the file mode check is POSIX only")
    cfg, personas, token, tf = https_remote["cfg"], https_remote["personas"], https_remote["token"], https_remote["tf"]
    if case == "mode":
        os.chmod(tf, 0o644)
    elif case == "empty":
        tf.write_text("  \n", encoding="utf-8")
    else:
        tf.unlink()
    with_url(cfg, "https://github.com/example/widget.git")
    real_run = run.subprocess.run

    def no_clone(argv, *a, **kw):
        if len(argv) > 1 and argv[1] == "clone":
            pytest.fail("git clone must not run when the push token file is bad")
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(run.subprocess, "run", no_clone)
    with pytest.raises(push.PushError) as exc:
        run.run_locked(cfg, personas, "7")
    assert want in str(exc.value) and token not in str(exc.value)
    assert not (Path(cfg["work"]["home"]) / "7").exists()
    st = state.load(cfg, "7")
    assert (st["status"], st["question"]["case"]) == ("waiting", 2)
    assert "The run stopped with PushError" in st["question"]["text"] and token not in st["question"]["text"]
