"""The detached run of `wb run-next`: the lock of an item, the work folder, and
the start of the run in a new session.

`wb run-next <id>` starts `python -m wb run-next <id> --foreground` detached
from the terminal (a new session on POSIX, a detached process on Windows),
with stdin the null device and its log in the item folder, and returns. The
foreground run holds an OS lock on run.flock of the item folder for the whole
run, then takes the lock file of the item: its PID and, on Linux, the boot id
and start time of the process, so that a PID that the system gives again after
a reboot does not hold the lock. A held OS lock or a live lock refuses a second
run; a dead lock is replaced, and the stage machine ends the open step of the
dead run (machine.recover). Nothing starts at boot.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from runner import ROOT, UsageError
from runner.step import _utc
from wb import machine, push, scratch, state, tracker

WINDOWS = sys.platform == "win32"


class Busy(Exception):
    """A live run holds the lock of the item; pid None: it has not written run.lock yet."""

    def __init__(self, pid, text=None):
        super().__init__(text or ("a run is going" if pid is None else f"a run is going (pid {pid})"))
        self.pid = pid


class Deploying(Busy):
    """A deploy of the runner clone holds its lock: no run and no approval starts."""

    def __init__(self):
        super().__init__(None, "a deploy is active: start again when it ends")


def deploy_lock_path() -> Path | None:
    """The deploy lock file in the .git folder of the code root (git never tracks it); None: no clone, no deploy.
    No env moves it: tests/conftest.py patches this function, in the test process and in its child processes."""
    return ROOT / ".git" / "wb-deploy.flock" if (ROOT / ".git").is_dir() else None


def _lock_shared(fd: int) -> None:
    """A shared OS lock with no wait: 2 probes of runs on 2 items never meet, a deploy (exclusive) meets each.
    Windows has no shared lock (a non-goal): there it is the exclusive lock of state.lock_fd."""
    if WINDOWS:
        state.lock_fd(fd, wait=False)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)


def lock_held(e: OSError) -> bool:
    """True when e is a held non-blocking OS lock: flock gives BlockingIOError; msvcrt.locking gives
    PermissionError (on POSIX PermissionError is a lock failure, not a held lock)."""
    return isinstance(e, BlockingIOError) or (WINDOWS and isinstance(e, PermissionError))


def _lock_deploy(path: Path, shared: bool = False) -> int:
    """The handle of the deploy lock file, held with no wait (shared: the probe of a run); Deploying when a
    deploy holds it."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        raise UsageError(f"cannot lock the deploy: {e}") from None
    try:
        _lock_shared(fd) if shared else state.lock_fd(fd, wait=False)
    except OSError as e:
        os.close(fd)
        if lock_held(e):
            raise Deploying() from None
        raise UsageError(f"cannot lock the deploy: {e}") from None
    except BaseException:  # an interrupt: the handle closes too
        os.close(fd)
        raise
    return fd


def check_deploy() -> None:
    """Raise Deploying while a deploy holds its lock; the probe lets go at once. No clone: no check."""
    path = deploy_lock_path()
    if path is not None:
        _unlock(_lock_deploy(path, shared=True))  # not state.unlock_fd: approve's unlock of run.flock is its first call


@contextlib.contextmanager
def deploy_lock(cfg: dict):
    """Hold the deploy lock for the with block. Deploying: another deploy; Busy: a run holds a run.flock of an
    item or of a wb review-pr. Each side takes its own lock, then checks the other with no wait: 1 side refuses."""
    path = deploy_lock_path()
    if path is None:
        raise UsageError("the code root is not a git clone: no deploy")
    fd = _lock_deploy(path)
    try:
        home = state.home(cfg)
        folders = lambda d: sorted(p for p in d.iterdir() if p.is_dir()) if d.is_dir() else []  # noqa: E731
        for name, folder in [(p.name, p) for p in folders(home)] + [
                (f"pr-reviews/{p.name}", p) for p in folders(home / "pr-reviews")]:
            try:
                run_fd = os.open(folder / "run.flock", os.O_RDWR)  # no O_CREAT: a folder with none has no run
            except FileNotFoundError:
                continue
            except OSError as e:
                raise UsageError(f"cannot lock the deploy: {e}") from None
            try:
                state.lock_fd(run_fd, wait=False)
            except OSError as e:
                os.close(run_fd)
                if lock_held(e):
                    raise Busy(None, f"a run is active: {name}") from None
                raise UsageError(f"cannot lock the deploy: {e}") from None
            except BaseException:  # an interrupt: the handle closes too
                os.close(run_fd)
                raise
            _unlock(run_fd)
        yield
    finally:
        _unlock(fd)


def lock_path(cfg: dict, item_id: str) -> Path:
    return state.item_dir(cfg, item_id) / "run.lock"


def log_path(cfg: dict, item_id: str) -> Path:
    return state.item_dir(cfg, item_id) / "run.log"


def start_token(pid: int) -> str | None:
    """Linux: the boot id and the start time of the process; None elsewhere or
    when the process does not exist."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return f"{boot}:{stat.rsplit(')', 1)[1].split()[19]}"  # field 22, starttime


def alive(pid, token) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if sys.platform.startswith("linux"):
        return token is not None and start_token(pid) == token
    if WINDOWS:  # never os.kill(pid, 0): on Windows it stops the process
        import ctypes

        k = ctypes.windll.kernel32
        k.OpenProcess.restype = ctypes.c_void_p
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        k.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        # shortcut: a PID that Windows gives again counts as alive; the install is Linux
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def holder(path: Path) -> int | None:
    """The PID of the live run that holds the lock, or None."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data["pid"] if alive(data.get("pid"), data.get("token")) else None


def take(path: Path) -> int:
    """Take the lock, or raise Busy; returns the handle of the OS lock for release. An OS lock on run.flock
    beside it is held for the whole run, before run.lock is read: 1 run replaces the lock of a dead run."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name("run.flock"), os.O_RDWR | os.O_CREAT, 0o600)  # not inherited: a step child keeps no lock
    try:
        if WINDOWS:
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise Busy(holder(path)) from None
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps({"pid": os.getpid(), "token": start_token(os.getpid()), "start": _utc()}),
                       encoding="utf-8")
        for _ in range(2):
            try:
                os.link(tmp, path)  # create with its whole content, or fail: never a half-written lock
                break
            except FileExistsError:
                pid = holder(path)
                if pid is not None:
                    raise Busy(pid) from None
                path.unlink(missing_ok=True)
        else:
            raise Busy(holder(path))
    except BaseException:
        _unlock(fd)
        raise
    finally:
        tmp.unlink(missing_ok=True)
    try:  # last: the refusals above stay as they are, and a deploy that scans after this sees run.flock held
        check_deploy()
    except BaseException:
        release(path, fd)  # the only close of fd here
        raise
    return fd


def _unlock(fd: int) -> None:
    try:
        if WINDOWS:
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)  # on POSIX the close ends the flock; a failed Windows unlock closes too, which ends the lock


def release(path: Path, fd: int) -> None:
    """run.lock goes first, then the OS lock; run.flock stays."""
    try:
        if json.loads(path.read_text(encoding="utf-8")).get("pid") == os.getpid():
            path.unlink()
    except (OSError, ValueError, AttributeError):
        pass
    _unlock(fd)


def _git(folder, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True)
    if r.returncode != 0:
        raise UsageError(f"git {' '.join(args[:2])} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def clone_access(cfg: dict | None, url: str):
    """(the URL that git calls, its environment or None, clean) of a clone of url: over https with the push
    token when cfg has delivery.push_token_file and url is GitHub; clean gives an error text with no token."""
    if cfg and (cfg.get("delivery") or {}).get("push_token_file") and push.ORIGIN.fullmatch(url):
        owner, name = push.repo(None, url)
        env, clean = push.git_env(cfg)
        return f"{push.GITHUB}/{owner}/{name}.git", env, clean
    return url, None, lambda text: str(text).strip()


def make_work_folder(st: dict, code_root: Path | None = None, *, cfg: dict | None = None) -> None:
    """When the work folder does not exist: a clone of work.url of the item, or
    of the origin of the code clone when it is null (over https with the push
    token when cfg has delivery.push_token_file and the URL is GitHub), the
    branch of the item from origin/<branch> when the origin has it, else from
    origin/<base>, and the git identity of the code clone in its local config
    (a step home has no git config). An existing folder of an item with a
    work.url must have that origin."""
    folder = Path(st["work"]["folder"])
    url = st["work"].get("url")
    if folder.exists():
        # the configured value: get-url would give the url.<base>.insteadOf rewrite of the host
        if url and (origin := _git(folder, "config", "--get", "remote.origin.url")) != url:
            raise UsageError(f"the work folder {folder} has the origin {origin}, not the repository of the item"
                             f" {url}; the owner deletes the folder by hand")
        return
    code_root = code_root or ROOT
    url = url or _git(code_root, "remote", "get-url", "origin")
    who = {k: _git(code_root, "config", k) for k in ("user.name", "user.email")}
    clone_url, env, clean = clone_access(cfg, url)
    use_token = env is not None
    try:
        try:
            # no checkout with the token environment: the checkout below runs no filter with the token
            r = subprocess.run(["git", "clone", "-q", "--no-checkout", clone_url, str(folder)], env=env,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=600)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise UsageError(f"git clone did not run: {clean(e)}") from None
        if r.returncode != 0:
            raise UsageError(f"git clone failed: {clean(r.stderr)}")
        if use_token:
            _git(folder, "remote", "set-url", "origin", url)
        branch = st["work"]["branch"]
        # a work folder that was lost: the branch on origin goes on, so the next push is a fast-forward
        on_origin = subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}"],
                                   cwd=folder, capture_output=True).returncode == 0
        _git(folder, "checkout", "-q", "-b", branch, f"origin/{branch if on_origin else st['work']['base']}")
        for k, v in who.items():
            _git(folder, "config", k, v)
    except UsageError:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def take_item(cfg: dict, item_id: str) -> int:
    """take() of the run lock of the item under answer.flock: a holder of answer.flock that saw no run
    saves before the run starts. take() never waits, so a holder of answer.flock that takes it cannot deadlock."""
    with state.answer_lock(cfg, item_id):
        return take(lock_path(cfg, item_id))


def run_locked(cfg: dict, personas: dict, item_id: str) -> dict:
    """The foreground run: the lock, the disk check, the work folder, then the stage machine."""
    state.load(cfg, item_id)  # the usage error of a bad id or a missing state, before any lock
    path = lock_path(cfg, item_id)
    fd = take_item(cfg, item_id)
    try:
        st = state.load(cfg, item_id)  # after the take: a save of wb approve or wb intake is in it
        if st["status"] == "running":
            why = disk_stop(cfg, item_id)
            if why:  # before the clone: a full /tmp fails it with an error that does not name the disk
                machine.ask(st, 2, why)
                state.save(cfg, st)
                machine.tell(cfg, tracker.make(cfg), st)
                return st
            make_work_folder(st, cfg=cfg)
        return machine.run_next(cfg, personas, item_id)
    except Exception as e:
        stopped(cfg, item_id, e)
        raise
    finally:
        release(path, fd)


def disk_stop(cfg: dict, item_id: str) -> str | None:
    """None, or the stop text of a disk below a limit of [disk]; a low /tmp gets 1 sweep (its lines go to the
    log) and a second check."""
    if any(c.startswith(f"{scratch.TMP} ") for c in scratch.low(cfg)):
        scratch.sweep(scratch.TMP, hours=scratch.limits(cfg)["sweep_hours"])
    why = scratch.check(cfg)
    return why and (f"Item {item_id} did not start: {why}. Run python -m wb scratch sweep, or delete old scratch"
                    " folders by hand, then wb answer.")


def stopped(cfg: dict, item_id: str, e: Exception) -> None:
    """An error after the lock: an item that is running on disk waits (case 2). The comment names the class
    and the log, never the error text; the error goes on. The wait is saved before the tracker write: a failed
    save changes no tracker item."""
    try:
        st = state.load(cfg, item_id)
        if st["status"] == "running":
            machine.ask(st, 2, f"The run stopped with {type(e).__name__}; the log is {log_path(cfg, item_id)}.")
            state.save(cfg, st)
            machine.tell(cfg, tracker.make(cfg), st)
    except Exception as w:  # never masks the first error
        e.add_note(f"the wait after it failed too: {type(w).__name__}")


def spawn(argv: list[str], log: Path) -> subprocess.Popen:
    """Start argv detached from the terminal, with its output appended to log."""
    kwargs: dict = {}
    if WINDOWS:
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True  # no hangup when the ssh link drops
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as out:
        return subprocess.Popen(argv, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                close_fds=True, **kwargs)
