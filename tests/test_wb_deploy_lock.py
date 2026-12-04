"""(part 1): the deploy lock. A deploy holds .git/wb-deploy.flock of the code root;
run.take and wb approve refuse while it is held, and run.deploy_lock refuses while a run holds a run.flock."""

from __future__ import annotations

import errno
import io
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from runner import UsageError
from test_wb_approve import Terminal, approve, high  # noqa: F401 (high is a fixture)
from wb import machine, run, state
from wb.cli import main

DEPLOYING = "a deploy is active: start again when it ends"
REAL_PATH = run.deploy_lock_path  # read at import: the autouse fixture of conftest.py patches it for each test


def free(path: Path) -> bool:
    """True when nobody holds the OS lock of path (or it does not exist); a no-wait probe that lets go."""
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return True
    try:
        state.lock_fd(fd, wait=False)
    except (BlockingIOError, PermissionError):
        os.close(fd)
        return False
    run._unlock(fd)
    return True


def deploy_handles(monkeypatch, name="wb-deploy.flock"):
    """Patch os.open and os.close: the fds of the files called name that os.open gave, the ones of them that os.close
    closed while open (an fd number is given again after its close), and the ones still open."""
    seen, real_open, real_close = {"opened": [], "closed": [], "open": set()}, os.open, os.close

    def opens(file, *a, **kw):
        fd = real_open(file, *a, **kw)
        if Path(file).name == name:
            seen["opened"].append(fd)
            seen["open"].add(fd)
        return fd

    def closes(fd):
        if fd in seen["open"]:
            seen["open"].remove(fd)
            seen["closed"].append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", opens)
    monkeypatch.setattr(os, "close", closes)
    return seen


def test_take_refuses_inside_a_deploy(high, monkeypatch, capsys):
    """AC 1: Deploying, no run.lock, run.flock free; the run-next line is the one of a Busy."""
    cfg, personas, _, _ = high
    path = run.lock_path(cfg, "7")
    with run.deploy_lock(cfg):
        with pytest.raises(run.Deploying) as e:
            run.take(path)
        assert not path.exists() and free(path.with_name("run.flock"))
        assert main(["run-next", "7", "--foreground"], cfg=cfg, personas=personas) == 1
    assert isinstance(e.value, run.Busy) and e.value.pid is None and str(e.value) == DEPLOYING
    assert capsys.readouterr().out.splitlines()[-1] == f"WB: RUN REFUSE 7 - {DEPLOYING}"
    run.release(path, run.take(path))  # after the deploy a run starts


def test_approve_refuses_inside_a_deploy(high, monkeypatch, capsys):
    """AC 2: the exact line, exit 1, no approval saved, run.flock free after."""
    cfg, personas, _, _ = high
    with run.deploy_lock(cfg):
        code, line = approve(monkeypatch, capsys, cfg, personas, "high", None)
    assert (code, line) == (1, f"WB: APPROVE REFUSE 7 - {DEPLOYING}")
    assert state.load(cfg, "7")["approvals"] == []
    assert free(run.lock_path(cfg, "7").with_name("run.flock"))


def test_a_deploy_refuses_while_an_item_runs(high):
    """AC 3: a run lock held by take refuses the deploy with the id; the deploy lock is free after."""
    cfg = high[0]
    path = run.lock_path(cfg, "7")
    fd = run.take(path)
    try:
        with pytest.raises(run.Busy) as e:
            with run.deploy_lock(cfg):
                pass
    finally:
        run.release(path, fd)
    assert type(e.value) is run.Busy and str(e.value) == "a run is active: 7"
    assert free(run.deploy_lock_path())
    with run.deploy_lock(cfg):  # the run ended: the deploy goes
        pass
    assert free(path.with_name("run.flock"))  # the scan let go of it


def test_a_deploy_refuses_while_a_pr_review_runs(high, monkeypatch):
    """AC 3: a held run.flock of a wb review-pr refuses; a folder with no run.flock gets none."""
    cfg = high[0]
    review, idle = state.home(cfg) / "pr-reviews" / "site-1", state.home(cfg) / "8"
    review.mkdir(parents=True)
    idle.mkdir()
    fd = run.take(review / "run.lock")
    seen = deploy_handles(monkeypatch, "run.flock")
    try:
        with pytest.raises(run.Busy) as e:
            with run.deploy_lock(cfg):
                pass
    finally:
        run.release(review / "run.lock", fd)
    assert str(e.value) == "a run is active: pr-reviews/site-1"
    assert len(seen["opened"]) == len(seen["closed"]) and not seen["open"]  # the refused probe closed too
    assert free(run.deploy_lock_path()) and not (idle / "run.flock").exists()


def test_a_second_deploy_refuses(high):
    """AC 4: a second deploy_lock while the first is held is Deploying; the first still holds it."""
    cfg = high[0]
    with run.deploy_lock(cfg):
        with pytest.raises(run.Deploying):
            with run.deploy_lock(cfg):
                pass
        assert not free(run.deploy_lock_path())
    assert free(run.deploy_lock_path())


def _take_refused(cfg):
    with run.deploy_lock(cfg), pytest.raises(run.Deploying):
        run.take(run.lock_path(cfg, "7"))


def _approve_refused(cfg):
    with run.deploy_lock(cfg):
        assert machine.approve(cfg, "7", "high", None, Terminal("7\n"), io.StringIO())[0] == DEPLOYING


def _deploy_deploying(cfg):
    with run.deploy_lock(cfg), pytest.raises(run.Deploying):
        with run.deploy_lock(cfg):
            pass


def _deploy_busy(cfg):
    path = run.lock_path(cfg, "7")
    fd = run.take(path)
    try:
        with pytest.raises(run.Busy, match="a run is active"), run.deploy_lock(cfg):
            pass
    finally:
        run.release(path, fd)


def _normal(cfg):
    path = run.lock_path(cfg, "7")
    run.release(path, run.take(path))
    with run.deploy_lock(cfg):
        pass


@pytest.mark.parametrize("case", [_take_refused, _approve_refused, _deploy_deploying, _deploy_busy, _normal])
def test_each_deploy_lock_handle_closes(high, monkeypatch, case):
    """AC 5: after each refusal and after a normal end, each open of wb-deploy.flock has its close."""
    cfg = high[0]
    seen = deploy_handles(monkeypatch)
    case(cfg)
    assert seen["opened"] and len(seen["opened"]) == len(seen["closed"]) and not seen["open"]
    assert free(run.deploy_lock_path())


@pytest.mark.parametrize("at", ["open", "lock", "permission"])
@pytest.mark.parametrize("who", ["take", "approve", "deploy_lock"])
def test_a_lock_error_is_a_usage_error(high, monkeypatch, who, at):
    """AC 5, Decided 2a: an OSError at the open or the lock of the deploy lock file that is not a held lock;
    take and approve let go of run.flock first, and take deletes its run.lock."""
    if at == "permission" and run.WINDOWS:  # rework 3: a PermissionError of flock is no held lock, of msvcrt it is
        pytest.skip("msvcrt.locking says PermissionError for a held lock")
    cfg = high[0]
    error = PermissionError(errno.EACCES, "denied") if at == "permission" else OSError(errno.EIO, "I/O error")
    seen, real_open, real_lock, real_shared = deploy_handles(monkeypatch), os.open, state.lock_fd, run._lock_shared

    def opens(file, *a, **kw):
        if at == "open" and Path(file).name == "wb-deploy.flock":
            raise OSError(errno.EIO, "I/O error")
        return real_open(file, *a, **kw)

    def lock_fd(fd, wait=True):
        if fd in seen["opened"]:
            raise error
        real_lock(fd, wait)

    def lock_shared(fd):  # the probe of take and approve
        if fd in seen["opened"]:
            raise error
        real_shared(fd)

    monkeypatch.setattr(os, "open", opens)
    monkeypatch.setattr(state, "lock_fd", lock_fd)
    monkeypatch.setattr(run, "_lock_shared", lock_shared)
    path = run.lock_path(cfg, "7")
    with pytest.raises(UsageError, match=rf"^cannot lock the deploy: \[Errno {error.errno}\] {error.strerror}$"):
        if who == "take":
            run.take(path)
        elif who == "approve":
            machine.approve(cfg, "7", "high", None, Terminal("7\n"), io.StringIO())
        else:
            with run.deploy_lock(cfg):
                pass
    assert not path.exists() and free(path.with_name("run.flock"))
    assert len(seen["opened"]) == len(seen["closed"]) and not seen["open"]
    assert state.load(cfg, "7")["approvals"] == []


def test_a_scan_error_is_a_usage_error(high, monkeypatch):
    """Decided for you: an OSError at the open of a run.flock in the scan, other than a missing file, fails
    closed with the usage error of Decided 2a, after the deploy lock is let go."""
    cfg, real_open = high[0], os.open
    (state.home(cfg) / "8").mkdir()
    (state.home(cfg) / "8" / "run.flock").touch()

    def opens(file, *a, **kw):
        if Path(file).name == "run.flock":
            raise OSError(errno.EACCES, "Permission denied")
        return real_open(file, *a, **kw)

    monkeypatch.setattr(os, "open", opens)
    with pytest.raises(UsageError, match=r"^cannot lock the deploy: \[Errno 13\] Permission denied$"):
        with run.deploy_lock(cfg):
            pass
    monkeypatch.setattr(os, "open", real_open)
    assert free(run.deploy_lock_path())


@pytest.mark.parametrize("git", ["none", "a file"])
def test_no_clone_no_check(high, monkeypatch, capsys, tmp_path, git):
    """AC 6: a code root with no .git folder (none, or the .git file of a worktree): take and approve work as
    before, and deploy_lock is a usage error."""
    cfg, personas, _, _ = high
    code = tmp_path / "code"
    code.mkdir()
    if git == "a file":
        (code / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    monkeypatch.setattr(run, "ROOT", code)
    monkeypatch.setattr(run, "deploy_lock_path", REAL_PATH)  # the real path form, not the one of the autouse fixture
    assert run.deploy_lock_path() is None
    path = run.lock_path(cfg, "7")
    run.release(path, run.take(path))
    code_, line = approve(monkeypatch, capsys, cfg, personas, "high", None)
    assert code_ == 0 and line.startswith("WB: APPROVE OK 7 high ")
    with pytest.raises(UsageError, match=r"^the code root is not a git clone: no deploy$"):
        with run.deploy_lock(cfg):
            pass
    assert not list(tmp_path.rglob("wb-deploy.flock"))


def test_the_lock_file_is_in_the_git_folder(high, monkeypatch, tmp_path):
    """Decided 1: the real path, read at call time, is .git/wb-deploy.flock of the code root."""
    cfg = high[0]
    (tmp_path / "code" / ".git").mkdir(parents=True)
    monkeypatch.setattr(run, "ROOT", tmp_path / "code")
    monkeypatch.setattr(run, "deploy_lock_path", REAL_PATH)  # the real path form, not the one of the autouse fixture
    assert run.deploy_lock_path() == tmp_path / "code" / ".git" / "wb-deploy.flock"
    with run.deploy_lock(cfg), pytest.raises(run.Deploying):
        run.take(run.lock_path(cfg, "7"))


def test_readme_names_the_deploy_lock(root):
    """AC 7: the run-next row and the approve row name the file and the refusal text."""
    lines = (root / "wb" / "README.md").read_text(encoding="utf-8").splitlines()
    for command in ("run-next", "approve"):
        row = next(line for line in lines if line.startswith(f"| `{command}` |"))
        assert ".git/wb-deploy.flock" in row and DEPLOYING in row, command


# --- rework round 1 ---

def test_a_child_process_gets_the_temporary_lock(no_real_deploy_lock):
    """Review finding 1: the autouse fixture reaches a child process, so the children of a test (as in
    test_2_processes_on_1_dead_lock_take_it_once) never meet the lock of a deploy of the code root."""
    said = subprocess.run([sys.executable, "-c", "from wb import run; print(run.deploy_lock_path())"],
                          cwd=run.ROOT, capture_output=True, text=True, check=True).stdout.strip()
    assert said == str(no_real_deploy_lock) == str(run.deploy_lock_path())  # the child and the test process


@pytest.mark.skipif(run.WINDOWS, reason="Windows has no shared lock (a non-goal): 2 probes can meet there")
def test_2_probes_at_once_do_not_refuse(high):
    """Review finding 2: the probe of a run or an approval on 1 item while another item probes is no deploy;
    take and approve go on. A deploy still refuses them (the tests above)."""
    import fcntl

    cfg, personas, _, _ = high
    other = os.open(run.deploy_lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)  # the probe of a run on another item, held right now
        path = run.lock_path(cfg, "7")
        run.release(path, run.take(path))
        assert machine.approve(cfg, "7", "high", None, Terminal("7\n"), io.StringIO())[0] is None
        with pytest.raises(run.Deploying):  # a deploy that meets a probe refuses: no run is cut off
            with run.deploy_lock(cfg):
                pass
    finally:
        os.close(other)
    assert free(run.deploy_lock_path())


@pytest.mark.parametrize("who", ["take", "deploy_lock", "the scan"])
def test_an_interrupt_at_the_lock_closes_each_handle(high, monkeypatch, who):
    """Review finding 3: a KeyboardInterrupt (not an OSError) at the lock of wb-deploy.flock, or of a run.flock
    in the scan, closes the handle that it opened."""
    cfg = high[0]
    name = "run.flock" if who == "the scan" else "wb-deploy.flock"
    if who == "the scan":
        (state.home(cfg) / "8").mkdir()
        (state.home(cfg) / "8" / "run.flock").touch()
    seen, real_lock, real_shared = deploy_handles(monkeypatch, name), state.lock_fd, run._lock_shared

    def stop(real):
        def lock(fd, *a, **kw):
            if fd in seen["opened"]:
                raise KeyboardInterrupt
            return real(fd, *a, **kw)
        return lock

    monkeypatch.setattr(state, "lock_fd", stop(real_lock))
    monkeypatch.setattr(run, "_lock_shared", stop(real_shared))
    path = run.lock_path(cfg, "7")
    with pytest.raises(KeyboardInterrupt):
        if who == "take":
            run.take(path)
        else:
            with run.deploy_lock(cfg):
                pass
    assert seen["opened"] and len(seen["opened"]) == len(seen["closed"]) and not seen["open"]
    monkeypatch.setattr(state, "lock_fd", real_lock)  # free() below locks a file that the patch would stop
    assert not path.exists() and free(run.deploy_lock_path())


# --- rework round 2 ---

@pytest.mark.parametrize("git", ["a folder", "none"])
def test_no_env_moves_the_deploy_lock(high, monkeypatch, tmp_path, git):
    """Second review, High: no env of the process moves the deploy lock or skips it. A run or an approval that
    inherits WORKBENCH_DEPLOY_LOCK from a deploy still meets the lock of .git/wb-deploy.flock, and a code root
    with no clone still has no deploy."""
    cfg = high[0]
    code = tmp_path / "code"
    code.mkdir()
    if git == "a folder":
        (code / ".git").mkdir()
    monkeypatch.setattr(run, "ROOT", code)
    monkeypatch.setattr(run, "deploy_lock_path", REAL_PATH)
    monkeypatch.setenv("WORKBENCH_DEPLOY_LOCK", str(tmp_path / "elsewhere.flock"))
    if git == "none":
        assert run.deploy_lock_path() is None
        with pytest.raises(UsageError, match=r"^the code root is not a git clone: no deploy$"):
            with run.deploy_lock(cfg):
                pass
    else:
        assert run.deploy_lock_path() == code / ".git" / "wb-deploy.flock"
        with run.deploy_lock(cfg), pytest.raises(run.Deploying):
            run.take(run.lock_path(cfg, "7"))
    assert not (tmp_path / "elsewhere.flock").exists()


@pytest.mark.parametrize("who", ["check_deploy", "deploy_lock"])
def test_a_failed_windows_unlock_still_closes_the_handle(high, monkeypatch, who):
    """Second review, Medium: on Windows an unlock that fails (msvcrt.locking raises) still closes the handle of
    wb-deploy.flock, so the lock is not held until the process ends. The error goes on."""
    cfg = high[0]

    def locking(fd, mode, n):
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setitem(sys.modules, "msvcrt", types.SimpleNamespace(LK_UNLCK=0, locking=locking))
    monkeypatch.setattr(run, "WINDOWS", True)
    monkeypatch.setattr(state, "lock_fd", lambda fd, wait=True: None)  # rework 3: the stub has no LK_NBLCK
    seen = deploy_handles(monkeypatch)
    with pytest.raises(OSError, match="Permission denied"):
        if who == "check_deploy":
            run.check_deploy()
        else:
            with run.deploy_lock(cfg):
                pass
    assert len(seen["opened"]) == 1 and seen["closed"] == seen["opened"] and not seen["open"]


def test_the_sitecustomize_of_the_tests_runs_a_hidden_one(tmp_path, monkeypatch, no_real_deploy_lock):
    """Rework round 2: the test-only sitecustomize.py of tests/conftest.py (it replaces the env that wb read) still
    runs a sitecustomize.py that it hides on sys.path, so a host that has one keeps it in the child processes."""
    (tmp_path / "sitecustomize.py").write_text("import builtins\nbuiltins.HIDDEN_RAN = True\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([os.environ["PYTHONPATH"], str(tmp_path)]))
    said = subprocess.run([sys.executable, "-c", "import builtins; from wb import run; "
                           "print(getattr(builtins, 'HIDDEN_RAN', False), run.deploy_lock_path())"],
                          cwd=run.ROOT, capture_output=True, text=True, check=True).stdout.split()
    assert said == ["True", str(no_real_deploy_lock)]


def test_a_windows_permission_error_at_the_lock_is_a_held_lock(monkeypatch):
    """Second review, Medium: msvcrt.locking says PermissionError for a held lock, so on Windows it stays Deploying."""
    monkeypatch.setattr(run, "WINDOWS", True)
    monkeypatch.setattr(run, "_lock_shared", lambda fd: (_ for _ in ()).throw(PermissionError(errno.EACCES, "held")))
    with pytest.raises(run.Deploying):
        run.check_deploy()


def test_approve_appends_its_wait_end_while_it_holds_run_flock(high, monkeypatch, capsys):
    """Second review, Medium: wait_end is appended after the save, with run.flock held, so a deploy refuses."""
    cfg, personas, _, _ = high
    tried, real_append = [], machine.events.append

    def append(cfg_, kind, *a, **kw):
        assert kind != "wait_end" or state.load(cfg, "7")["approvals"]  # after the save
        with pytest.raises(run.Busy) as e, run.deploy_lock(cfg):
            pass
        tried.append(str(e.value))
        return real_append(cfg_, kind, *a, **kw)

    monkeypatch.setattr(machine.events, "append", append)
    assert approve(monkeypatch, capsys, cfg, personas, "high", None)[0] == 0 and tried == ["a run is active: 7"]


# --- POSIX PermissionError on run.flock ---

@pytest.mark.parametrize("error, windows, expected", [
    (BlockingIOError(), False, True),
    (BlockingIOError(), True, True),
    (PermissionError(errno.EACCES, "Permission denied"), False, False),
    (PermissionError(errno.EACCES, "Permission denied"), True, True),
    (OSError(errno.EIO, "I/O error"), False, False),
    (OSError(errno.EIO, "I/O error"), True, False),
])
def test_lock_held(monkeypatch, error, windows, expected):
    """BlockingIOError is held on every OS; PermissionError only on Windows; other OSError is not."""
    monkeypatch.setattr(run, "WINDOWS", windows)
    assert run.lock_held(error) is expected


@pytest.mark.skipif(run.WINDOWS, reason="msvcrt.locking says PermissionError for a held lock")
def test_a_posix_permission_error_on_a_run_flock_is_a_usage_error(high, monkeypatch):
    """a POSIX PermissionError from locking a run.flock in the scan is a UsageError, not Busy;
    the run.flock handle closes and the deploy lock is free after."""
    cfg = high[0]
    (state.home(cfg) / "8").mkdir()
    (state.home(cfg) / "8" / "run.flock").touch()
    seen, real_lock = deploy_handles(monkeypatch, "run.flock"), state.lock_fd

    def lock_fd(fd, wait=True):
        if fd in seen["open"]:
            raise PermissionError(errno.EACCES, "Permission denied")
        real_lock(fd, wait)

    monkeypatch.setattr(state, "lock_fd", lock_fd)
    with pytest.raises(UsageError, match=r"^cannot lock the deploy: \[Errno 13\] Permission denied$"):
        with run.deploy_lock(cfg):
            pass
    assert seen["opened"] and len(seen["opened"]) == len(seen["closed"]) and not seen["open"]
    monkeypatch.setattr(state, "lock_fd", real_lock)
    assert free(run.deploy_lock_path())


def test_a_windows_permission_error_on_a_run_flock_is_an_active_run(high, monkeypatch):
    """with run.WINDOWS True, a PermissionError from locking a run.flock in the scan raises Busy."""
    cfg = high[0]
    (state.home(cfg) / "8").mkdir()
    (state.home(cfg) / "8" / "run.flock").touch()
    seen, real_lock = deploy_handles(monkeypatch, "run.flock"), state.lock_fd
    if sys.platform != "win32":
        monkeypatch.setitem(sys.modules, "msvcrt", types.SimpleNamespace(LK_UNLCK=0, locking=lambda *a: None))
    monkeypatch.setattr(run, "WINDOWS", True)

    def lock_fd(fd, wait=True):
        if fd in seen["open"]:
            raise PermissionError(errno.EACCES, "Permission denied")
        real_lock(fd, wait)

    monkeypatch.setattr(state, "lock_fd", lock_fd)
    with pytest.raises(run.Busy, match=r"^a run is active: 8$") as e:
        with run.deploy_lock(cfg):
            pass
    assert type(e.value) is run.Busy
    assert seen["opened"] and len(seen["opened"]) == len(seen["closed"]) and not seen["open"]
    monkeypatch.setattr(state, "lock_fd", real_lock)
    assert free(run.deploy_lock_path())
