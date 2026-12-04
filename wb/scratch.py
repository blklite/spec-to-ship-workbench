"""`wb scratch check` and `wb scratch sweep [--dry-run]`: the free inodes and
space of /tmp, state.home and work.home against the limits of [disk], and the
sweep of the old scratch folders of /tmp (runner/scratch.py names them).

The sweep looks only at the top of its root: a folder of the runner user whose
name is a scratch name, whose own time and the time of each file in it are older
than disk.sweep_hours, and that no process of the runner user uses (its cwd or
an open file under it, from /proc). It never follows a link. A process of the
runner user that it may not read is skipped and counted (`<n> processes
unreadable`): a folder is deleted when it is old and no readable process uses
it. With no /proc process list, it deletes nothing and exits 2.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
import time
from pathlib import Path

from runner import UsageError
from runner.scratch import NAME, folder  # noqa: F401 (folder: the helper of a gate or a reference run)
from wb import state

TMP = Path("/tmp")
PROC = Path("/proc")
DEFAULTS = {"tmp_inodes": 100000, "tmp_mb": 1024, "home_inodes": 20000, "home_mb": 512, "sweep_hours": 12}


def limits(cfg: dict) -> dict:
    """The [disk] keys, each a whole number above 0; a missing key takes its default."""
    table = cfg.get("disk", {})
    if not isinstance(table, dict):
        raise UsageError("disk must be a table")
    out = {**DEFAULTS, **table}
    for key, value in out.items():
        if key not in DEFAULTS:
            raise UsageError(f"disk.{key} is not a key of [disk]")
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise UsageError(f"disk.{key} must be a whole number above 0")
    return out


def statfs(path: Path) -> tuple[int | None, int] | None:
    """(free inodes, free MB) of the file system of path; inodes None when it has no count (btrfs), None when
    it cannot be read (a missing path, no os.statvfs)."""
    try:
        s = os.statvfs(path)
    except (AttributeError, OSError):
        return None
    return (s.f_favail if s.f_files else None), s.f_bavail * s.f_frsize // 2 ** 20


def nearest(path: Path) -> Path:
    """path, or its nearest folder that exists: a home that the first run makes is on that file system."""
    while not os.path.exists(path) and path.parent != path:
        path = path.parent
    return path


def low(cfg: dict, free=None, factor: int = 1) -> list[str]:
    """The clause of each measure below factor times its limit, the lowest share of its limit first; a tie keeps
    the order /tmp, state.home, work.home. free(path): (inodes or None, MB) or None; default statfs. A missing
    path is measured at its nearest folder that exists; the clause names the configured path."""
    lim = limits(cfg)
    homes = [(TMP, "tmp")]
    for table in ("state", "work"):
        try:
            homes.append((state.under_root(cfg[table]["home"]), "home"))
        except (KeyError, TypeError):
            pass  # state.load and intake give the usage error of a missing home
    out = []
    for path, kind in homes:
        got = (free or statfs)(nearest(path))
        if got is None:
            continue
        inodes, mb = got
        if inodes is not None and inodes < factor * lim[f"{kind}_inodes"]:
            out.append((inodes / lim[f"{kind}_inodes"],
                        f"{path} has {inodes} free inodes (the limit is {lim[f'{kind}_inodes']})"))
        if mb < factor * lim[f"{kind}_mb"]:
            out.append((mb / lim[f"{kind}_mb"], f"{path} has {mb} MB free (the limit is {lim[f'{kind}_mb']} MB)"))
    return [clause for _, clause in sorted(out, key=lambda m: m[0])]  # stable: the tie order stays


def check(cfg: dict, free=None) -> str | None:
    """None, or the clause of the lowest measure below its limit: `<path> has N free inodes (the limit is L)`
    or `<path> has N MB free (the limit is L MB)`."""
    return next(iter(low(cfg, free)), None)


GONE = (FileNotFoundError, ProcessLookupError)  # the process ended, or the file closed, since the list


def _uses(proc: Path, uid: int, unreadable: set[int]) -> list[tuple[int, str]]:
    """(pid, path) of the cwd and each open file of each process of uid. The cwd and the fd list are read apart;
    a process that ended is skipped, a file closed since the list too. Any other failure (a permission error) adds
    the pid to unreadable (owner ruling): what of that process can be read still counts, the rest is skipped."""
    def read(pid: int, fn, path: Path):
        try:
            return fn(path)
        except GONE:
            return None
        except OSError:
            unreadable.add(pid)
            return None

    out = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        st = read(pid, os.lstat, entry)
        if st is None or st.st_uid != uid:
            continue
        links = [entry / "cwd"] + [entry / "fd" / name for name in read(pid, os.listdir, entry / "fd") or []]
        out += [(pid, target) for target in (read(pid, os.readlink, link) for link in links) if target is not None]
    return out


def _user(path: str, uses: list[tuple[int, str]]) -> int | None:
    return next((pid for pid, p in uses if p == path or p.startswith(path + os.sep)), None)


def _old(path: str, before: float) -> bool:
    """The folder time and the time of each entry under it are older than before; the walk stops at the first
    newer one, and a folder that cannot be read is not old."""
    if os.lstat(path).st_mtime >= before:
        return False
    failed = []
    for top, dirs, files in os.walk(path, onerror=failed.append):  # followlinks is False
        for name in dirs + files:
            try:
                if os.lstat(os.path.join(top, name)).st_mtime >= before:
                    return False
            except FileNotFoundError:  # removed since the list: the folder is in use
                return False
    return not failed


def _delete(path: str) -> None:
    """rmtree; a failed delete makes its parent folder under path writable by its owner, once, and tries again
    (a Go module cache is read-only). It never changes path's own parent and never follows a link."""
    def writable(func, p, exc):
        parent = os.path.dirname(p)
        st = os.lstat(parent)
        if not (parent == path or parent.startswith(path + os.sep)) or not stat.S_ISDIR(st.st_mode) \
                or stat.S_IMODE(st.st_mode) & stat.S_IRWXU == stat.S_IRWXU:
            raise exc if isinstance(exc, BaseException) else exc[1]
        os.chmod(parent, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
        func(p)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=writable)
    else:
        shutil.rmtree(path, onerror=writable)


def sweep(root: Path = TMP, *, hours: int = DEFAULTS["sweep_hours"], dry_run: bool = False, proc: Path = PROC,
          uid: int | None = None, out=print) -> int:
    """Delete the old idle scratch folders of uid (default: this user) at the top of root; 1 line for each
    scratch name, then `<n> processes unreadable` when n processes of uid could not be read (they are skipped: a
    folder goes when it is old and no readable process uses it). 0, 1 when a delete failed, 2 when /proc has no
    process list: then nothing is deleted."""
    if not (proc / str(os.getpid())).is_dir():
        out(f"cannot tell: {proc} has no process list; nothing is deleted")
        return 2
    uid = os.getuid() if uid is None else uid
    real = os.path.realpath(root)
    before = time.time() - hours * 3600
    unreadable: set[int] = set()
    code = _sweep(real, before, dry_run, proc, uid, out, unreadable)
    if unreadable:
        out(f"{len(unreadable)} processes unreadable")
    return code


def _sweep(real: str, before: float, dry_run: bool, proc: Path, uid: int, out, unreadable: set[int]) -> int:
    uses = _uses(proc, uid, unreadable)
    code = 0
    for name in sorted(os.listdir(real)):
        if not NAME.fullmatch(name):
            continue  # never entered
        path = os.path.join(real, name)
        try:
            st = os.lstat(path)
            if not stat.S_ISDIR(st.st_mode):  # lstat: a link is no folder
                verdict = "kept: not a folder"
            elif st.st_uid != uid:
                verdict = "kept: not mine"
            elif not _old(path, before):
                verdict = "kept: younger"
            elif (pid := _user(path, uses)) is not None or \
                    (pid := _user(path, _uses(proc, uid, unreadable))) is not None:
                verdict = f"kept: in use by pid {pid}"  # the second look narrows the race with a new user
            elif dry_run:
                verdict = "would delete"
            else:
                _delete(path)  # never runner.scratch.remove: its chmod of a failed path follows a link
                verdict = "delete"
        except OSError as e:
            verdict, code = f"failed: {e.strerror or type(e).__name__}", 1
        out(f"{verdict} {path}")
    return code
