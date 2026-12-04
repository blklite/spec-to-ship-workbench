"""the free inodes and space check, the sweep of the old scratch
folders of /tmp, and the scratch folder that removes itself."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from runner import scratch as runner_scratch
from wb import scratch
from wb.cli import main
from wb_fakes import make_cfg

OLD = time.time() - 13 * 3600
FINE = (10 ** 9, 10 ** 9)
REAL_STATFS = scratch.statfs  # conftest gives each test a fine disk
needs_proc = pytest.mark.skipif(not Path(f"/proc/{os.getpid()}/fd").is_dir() or not hasattr(os, "getuid"),
                                reason="no /proc: the sweep deletes nothing")


def fake_free(cfg, **low):
    """free(path) with each path fine but the ones in low: {"tmp"|"state"|"work": (inodes, MB)}. The homes are
    made: a missing one is measured at its nearest folder that exists."""
    paths = {"tmp": scratch.TMP, "state": Path(cfg["state"]["home"]), "work": Path(cfg["work"]["home"])}
    for home in (paths["state"], paths["work"]):
        home.mkdir(parents=True, exist_ok=True)
    by_path = {paths[k]: v for k, v in low.items()}
    return lambda path: by_path.get(Path(path), FINE)


# --- AC 1: the check ---

def test_check_inodes_low_only(tmp_path):
    cfg, _ = make_cfg(tmp_path)
    assert scratch.check(cfg, free=fake_free(cfg, tmp=(3, 10 ** 6))) == \
        "/tmp has 3 free inodes (the limit is 100000)"
    assert scratch.check(cfg, free=fake_free(cfg, state=(19999, 10 ** 6))) == \
        f"{cfg['state']['home']} has 19999 free inodes (the limit is 20000)"


def test_check_space_low_only(tmp_path):
    cfg, _ = make_cfg(tmp_path)
    assert scratch.check(cfg, free=fake_free(cfg, tmp=(10 ** 6, 90))) == "/tmp has 90 MB free (the limit is 1024 MB)"
    assert scratch.check(cfg, free=fake_free(cfg, work=(10 ** 6, 100))) == \
        f"{cfg['work']['home']} has 100 MB free (the limit is 512 MB)"


def test_check_both_fine_and_at_the_limit(tmp_path):
    cfg, _ = make_cfg(tmp_path)
    assert scratch.check(cfg, free=fake_free(cfg)) is None
    at = fake_free(cfg, tmp=(100000, 1024), state=(20000, 512), work=(20000, 512))
    assert scratch.check(cfg, free=at) is None


def test_check_names_the_lowest_and_skips_what_it_cannot_read(tmp_path):
    cfg, _ = make_cfg(tmp_path)
    free = fake_free(cfg, tmp=(50000, 1000), state=(1000, 10 ** 6))  # 0.5, 0.98 and 0.05 of the limits
    assert scratch.check(cfg, free=free).startswith(f"{cfg['state']['home']} has 1000 free inodes")
    assert scratch.check(cfg, free=lambda p: None) is None  # a missing path, no os.statvfs
    assert scratch.check(cfg, free=lambda p: (None, 10 ** 6)) is None  # no inode count (btrfs)
    cfg["disk"]["tmp_mb"] = 2000
    assert scratch.check(cfg, free=fake_free(cfg, tmp=(10 ** 6, 1500))) == \
        "/tmp has 1500 MB free (the limit is 2000 MB)"


def test_check_measures_a_missing_home_on_its_nearest_folder(tmp_path):
    cfg, _ = make_cfg(tmp_path)  # work.home does not exist yet: the first run makes it
    work = Path(cfg["work"]["home"]) / "deeper" / "still"
    cfg["work"]["home"] = str(work)
    Path(cfg["state"]["home"]).mkdir()
    seen = []

    def free(path):
        seen.append(Path(path))
        return (10 ** 6, 100) if Path(path) == tmp_path else FINE

    assert not work.parent.parent.exists()
    assert scratch.check(cfg, free=free) == f"{work} has 100 MB free (the limit is 512 MB)"
    assert tmp_path in seen and work not in seen


def test_check_reads_the_real_file_systems(tmp_path):
    cfg, _ = make_cfg(tmp_path)
    got = REAL_STATFS(tmp_path)
    assert got is not None and got[1] >= 0
    assert REAL_STATFS(tmp_path / "missing") is None


@pytest.mark.parametrize("value", [0, -1, "1", True, 1.5])
def test_check_refuses_a_bad_disk_value(tmp_path, value):
    cfg, _ = make_cfg(tmp_path)
    cfg["disk"]["tmp_inodes"] = value
    with pytest.raises(scratch.UsageError, match="disk.tmp_inodes"):
        scratch.check(cfg, free=fake_free(cfg))


def test_check_command_exits_0_or_1(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    assert main(["scratch", "check"], cfg=cfg, personas=personas) == 0
    assert capsys.readouterr().out == "WB: SCRATCH OK\n"
    monkeypatch.setattr(scratch, "statfs", fake_free(cfg, tmp=(3, 10 ** 6)))
    assert main(["scratch", "check"], cfg=cfg, personas=personas) == 1
    assert capsys.readouterr().out == "WB: SCRATCH LOW - /tmp has 3 free inodes (the limit is 100000)\n"


# --- AC 3 to 5: the sweep ---

def aged(path: Path, when: float = OLD) -> Path:
    """Set the time of path and of each entry under it, deepest first."""
    for top, dirs, files in os.walk(path, topdown=False):
        for name in dirs + files:
            os.utime(os.path.join(top, name), (when, when), follow_symlinks=False)
    os.utime(path, (when, when), follow_symlinks=False)
    return path


def make(root: Path, name: str, when: float = OLD) -> Path:
    (root / name / "a" / "b").mkdir(parents=True)
    (root / name / "a" / "b" / "f.txt").write_text("x", encoding="utf-8")
    return aged(root / name, when)


UNREADABLE = re.compile(r"[1-9][0-9]* processes unreadable")


def host_free(lines: list[str]) -> list[str]:
    """The lines of a sweep on the real /proc with no count line: a host may hold processes of this user that the
    sweep may not read (an SSH session), so that line depends on the host."""
    return [line for line in lines if not UNREADABLE.fullmatch(line)]


def run(root, **kw):
    """(exit, lines) of a sweep; on the real /proc (no proc= given) with host_free lines."""
    lines = []
    code = scratch.sweep(root, out=lines.append, **kw)
    return code, (lines if "proc" in kw else host_free(lines))


@needs_proc
def test_sweep_deletes_an_old_idle_folder_of_each_pattern(tmp_path):
    names = ["pt720b-bt", "pt678-taIj", "cr36", "bt12", "gate-tests-baseline-x1", "reference-77-abc_9"]
    for n in names:
        make(tmp_path, n)
    code, lines = run(tmp_path)
    assert code == 0 and lines == [f"delete {tmp_path / n}" for n in sorted(names)]
    assert list(tmp_path.iterdir()) == []


@needs_proc
def test_sweep_keeps_young_deep_fresh_unmatched_link_and_other_user(tmp_path):
    make(tmp_path, "pt1", time.time())  # younger
    deep = make(tmp_path, "pt2")
    os.utime(deep / "a" / "b" / "f.txt")  # a fresh file 3 levels deep, the folders stay old
    for n in ("claude-1000", "tmp.X", "pt12xy", "ptx", "cr1-a.b", "reference-77"):
        make(tmp_path, n)  # no scratch name
    target = make(tmp_path, "other-place")
    (tmp_path / "pt3").symlink_to(target)
    (tmp_path / "pt4").write_text("a file", encoding="utf-8")
    os.utime(tmp_path / "pt4", (OLD, OLD))
    code, lines = run(tmp_path)
    assert code == 0 and lines == [f"kept: younger {tmp_path / 'pt1'}", f"kept: younger {tmp_path / 'pt2'}",
                                   f"kept: not a folder {tmp_path / 'pt3'}", f"kept: not a folder {tmp_path / 'pt4'}"]
    assert len(list(tmp_path.iterdir())) == 11 and (target / "a" / "b" / "f.txt").exists()
    make(tmp_path, "pt5")
    code, lines = run(tmp_path, uid=os.getuid() + 1)  # each folder is of another user
    assert f"kept: not mine {tmp_path / 'pt5'}" in lines and (tmp_path / "pt5").exists()


@needs_proc
def test_sweep_keeps_a_folder_it_cannot_read(tmp_path):
    folder = make(tmp_path, "pt9")
    (folder / "a").chmod(0)
    try:
        if os.access(folder / "a", os.R_OK):
            pytest.skip("root reads each folder")
        assert run(tmp_path) == (0, [f"kept: younger {folder}"])
    finally:
        (folder / "a").chmod(0o755)


@needs_proc
def test_sweep_live_folders_stay_at_any_age(tmp_path):
    cwd, held = make(tmp_path, "pt1"), make(tmp_path, "pt2")
    sleeper = subprocess.Popen(["sleep", "60"], cwd=cwd)
    holder = subprocess.Popen([sys.executable, "-c", "import sys, time; f = open(sys.argv[1]); print(1, flush=True);"
                               " time.sleep(60)", str(held / "a" / "b" / "f.txt")], cwd=tmp_path,
                              stdout=subprocess.PIPE)
    try:
        assert holder.stdout.readline() == b"1\n"
        code, lines = run(tmp_path)
        assert code == 0 and lines == [f"kept: in use by pid {sleeper.pid} {cwd}",
                                       f"kept: in use by pid {holder.pid} {held}"]
        assert cwd.exists() and held.exists()
    finally:
        for p in (sleeper, holder):
            p.kill()
            p.wait()
    assert run(tmp_path)[1] == [f"delete {cwd}", f"delete {held}"]


def test_sweep_no_proc_deletes_nothing_and_exits_2(tmp_path):
    root, proc = tmp_path / "root", tmp_path / "proc"
    root.mkdir()
    proc.mkdir()
    make(root, "pt1")
    assert run(root, proc=proc) == (2, [f"cannot tell: {proc} has no process list; nothing is deleted"])
    assert (root / "pt1").exists()


@needs_proc
def test_sweep_dry_run_deletes_none_then_the_real_run_deletes_the_same(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    root = tmp_path / "root"
    root.mkdir()
    for n in ("pt1", "cr2", "bt3-x"):
        make(root, n)
    make(root, "pt4", time.time())
    monkeypatch.setattr(scratch, "TMP", root)
    assert main(["scratch", "sweep", "--dry-run"], cfg=cfg, personas=personas) == 0
    dry = host_free(capsys.readouterr().out.splitlines())
    assert dry == [f"would delete {root / 'bt3-x'}", f"would delete {root / 'cr2'}", f"would delete {root / 'pt1'}",
                   f"kept: younger {root / 'pt4'}"]
    assert sorted(p.name for p in root.iterdir()) == ["bt3-x", "cr2", "pt1", "pt4"]
    assert main(["scratch", "sweep"], cfg=cfg, personas=personas) == 0
    real = host_free(capsys.readouterr().out.splitlines())
    assert real == [line.replace("would delete", "delete") for line in dry]
    assert [p.name for p in root.iterdir()] == ["pt4"]


@needs_proc
def test_sweep_dry_run_takes_the_hours_of_the_config(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    root = tmp_path / "root"
    root.mkdir()
    make(root, "pt1", time.time() - 2 * 3600)
    monkeypatch.setattr(scratch, "TMP", root)
    cfg["disk"]["sweep_hours"] = 1
    assert main(["scratch", "sweep", "--dry-run"], cfg=cfg, personas=personas) == 0
    assert host_free(capsys.readouterr().out.splitlines()) == [f"would delete {root / 'pt1'}"]


# --- AC 6: the own cleanup ---

def test_folder_removed_on_a_pass_and_on_an_exception(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_scratch.tempfile, "tempdir", str(tmp_path))
    with scratch.folder("pt755-") as a:
        assert a.parent == tmp_path and scratch.NAME.fullmatch(a.name) and a.is_dir()
        (a / "x").write_text("x", encoding="utf-8")
    assert not a.exists()
    with pytest.raises(RuntimeError, match="boom"):
        with scratch.folder("gate-tests-baseline-") as b:
            assert scratch.NAME.fullmatch(b.name)
            raise RuntimeError("boom")
    assert not b.exists() and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("prefix", ["pt755", "tmp-", "pt755x-y-", "reference-77"])
def test_folder_refuses_a_prefix_that_is_no_scratch_name(prefix):
    with pytest.raises(ValueError, match="not a scratch name prefix"):
        with scratch.folder(prefix):
            pass


def test_the_wb_readme_states_the_scratch_commands_and_the_gate_recipe(root):
    from wb import cli

    text = (root / "wb" / "README.md").read_text(encoding="utf-8")
    for command in ("python -m wb scratch check", "python -m wb scratch sweep [--dry-run]"):
        assert f"\n{command}\n" in text and command in cli.__doc__, command
    recipe = text.split("\n## Scratch folders\n", 1)[1].split("\n## ", 1)[0]
    for need in ("`(pt|bt|cr)<id>[-<suffix>]`", "`gate-tests-baseline-<suffix>`", "`reference-<id>-<suffix>`",
                 "`trap", "`python -m wb scratch sweep`", "`kept: in use by pid <n>`", "`disk.sweep_hours`",
                 "`0 4 * * * python -m wb scratch sweep`",
                 "the sweep cannot see a non-dumpable process of the runner user (`ssh-agent`, an SSH session)",
                 "`<n> processes unreadable`", "no readable process of the runner user uses"):
        assert need in recipe, need
    config = text.split("\n## Config\n", 1)[1].split("\n## ", 1)[0]
    for key in scratch.DEFAULTS:
        assert f"`disk.{key}`" in config, key


@needs_proc
def test_sweep_a_failed_delete_prints_failed_and_exits_1(tmp_path, monkeypatch):
    make(tmp_path, "pt1")
    make(tmp_path, "pt2")

    def refuse(path, **kw):
        if path.endswith("pt1"):
            raise PermissionError(13, "Permission denied")
        shutil_rmtree(path, **kw)

    shutil_rmtree = scratch.shutil.rmtree
    monkeypatch.setattr(scratch.shutil, "rmtree", refuse)
    assert run(tmp_path) == (1, [f"failed: Permission denied {tmp_path / 'pt1'}", f"delete {tmp_path / 'pt2'}"])


@needs_proc
def test_sweep_deletes_a_folder_with_a_read_only_folder_and_changes_nothing_outside(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = make(tmp_path, "outside")
    folder = make(root, "pt1")
    (folder / "a" / "b" / "link").symlink_to(outside / "a" / "b" / "f.txt")
    (folder / "a" / "b").chmod(0o555)  # a Go module cache
    aged(folder)
    mode = (outside / "a" / "b" / "f.txt").stat().st_mode
    root.chmod(0o755)
    assert run(root) == (0, [f"delete {folder}"]) and not folder.exists()
    assert (outside / "a" / "b" / "f.txt").stat().st_mode == mode and root.stat().st_mode & 0o777 == 0o755


def test_sweep_a_file_closed_during_the_scan_skips_only_that_file(tmp_path):
    proc = tmp_path / "proc"
    entry = proc / "42"
    (entry / "fd").mkdir(parents=True)
    # no cwd: readlink fails with ENOENT, as for a process that ended (another error counts the process unreadable)
    (entry / "fd" / "1").symlink_to(tmp_path / "pt1" / "f.txt")
    unreadable = set()
    uses = scratch._uses(proc, os.stat(entry).st_uid, unreadable)
    assert scratch._user(str(tmp_path / "pt1"), uses) == 42 and scratch._user(str(tmp_path / "pt2"), uses) is None
    assert unreadable == set()


# --- rework rounds 1 and 3: a process whose use cannot be read is counted (owner ruling); a vanished one is skipped ---

def fake_proc(tmp_path: Path, folder: Path) -> Path:
    """A /proc with this process (the check that /proc lists processes) and pid 42 of this user, whose cwd is
    folder and whose fd list is empty."""
    proc = tmp_path / "proc"
    (proc / str(os.getpid()) / "fd").mkdir(parents=True)
    (proc / str(os.getpid()) / "cwd").symlink_to(tmp_path)
    (proc / "42" / "fd").mkdir(parents=True)
    (proc / "42" / "cwd").symlink_to(folder)
    return proc


@pytest.fixture(params=[12342, 12343])
def fake_proc_pid(request, monkeypatch):
    """Run the path-tail sweep cases with a PID ending in each fake PID."""
    monkeypatch.setattr(os, "getpid", lambda: request.param)


def matches_path_tail(path, tail: str) -> bool:
    parts = Path(tail).parts
    return isinstance(path, (str, os.PathLike)) and Path(path).parts[-len(parts):] == parts


def denied(monkeypatch, name: str, tail: str, exc: type[OSError] = PermissionError) -> None:
    """scratch.os.<name>(path) raises exc for paths whose last components match tail."""
    real = getattr(os, name)

    def fn(path, *a, **k):
        if matches_path_tail(path, tail):
            raise exc(13 if exc is PermissionError else 2, os.strerror(13 if exc is PermissionError else 2), str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(scratch.os, name, fn)


@pytest.mark.parametrize("name, tail", [("lstat", "proc/42"), ("listdir", "42/fd"), ("readlink", "42/cwd")])
def test_sweep_a_process_it_may_not_read_is_counted_and_the_sweep_goes_on(tmp_path, monkeypatch, fake_proc_pid, name, tail):
    """Owner ruling (rework round 3): a process of the runner user that cannot be read is skipped and counted; a
    folder is deleted when it is old and no readable process uses it, and the exit stays 0."""
    root = tmp_path / "root"
    root.mkdir()
    folder = make(root, "pt1")
    proc = fake_proc(tmp_path, tmp_path / "elsewhere")  # pid 42 is no user of pt1 that the sweep can see
    denied(monkeypatch, name, tail)
    assert run(root, proc=proc, dry_run=True) == (0, [f"would delete {folder}", "1 processes unreadable"])
    assert folder.exists()
    assert run(root, proc=proc) == (0, [f"delete {folder}", "1 processes unreadable"]) and not folder.exists()


def test_sweep_an_unreadable_process_and_an_old_idle_folder_deletes_it_and_prints_the_count(tmp_path, monkeypatch, fake_proc_pid):
    """The test of the owner ruling: a fake /proc with 1 unreadable process (its /proc folder cannot be listed or
    read at all) and 1 old idle folder."""
    root = tmp_path / "root"
    root.mkdir()
    folder = make(root, "pt1")
    proc = fake_proc(tmp_path, folder)  # pid 42 would use pt1, but nothing of it can be read
    for name, tail in (("lstat", "proc/42"), ("listdir", "42/fd"), ("readlink", "42/cwd")):
        denied(monkeypatch, name, tail)
    assert run(root, proc=proc) == (0, [f"delete {folder}", "1 processes unreadable"]) and not folder.exists()


def test_sweep_an_unreadable_fd_list_still_reads_the_cwd(tmp_path, monkeypatch, fake_proc_pid):
    """A process whose fd list cannot be read is counted, and its readable cwd still keeps its folder."""
    root = tmp_path / "root"
    root.mkdir()
    folder = make(root, "pt1")
    proc = fake_proc(tmp_path, folder)
    denied(monkeypatch, "listdir", "42/fd")
    assert run(root, proc=proc) == (0, [f"kept: in use by pid 42 {folder}", "1 processes unreadable"])
    assert folder.exists()


def test_sweep_a_process_it_may_not_read_at_the_second_look_is_counted_once(tmp_path, monkeypatch, fake_proc_pid):
    root = tmp_path / "root"
    root.mkdir()
    folder = make(root, "pt1")
    proc = fake_proc(tmp_path, tmp_path / "elsewhere")
    real, looks = os.listdir, []

    def second_denied(path, *a, **k):
        if matches_path_tail(path, "42/fd"):
            looks.append(path)
            if len(looks) >= 2:
                raise PermissionError(13, "Permission denied", str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(scratch.os, "listdir", second_denied)
    assert run(root, proc=proc) == (0, [f"delete {folder}", "1 processes unreadable"])
    assert not folder.exists() and len(looks) == 2


def test_sweep_a_readable_user_still_keeps_its_folder_next_to_an_unreadable_process(tmp_path, monkeypatch, fake_proc_pid):
    """The unreadable count never makes a used folder deletable: pid 42 uses pt1, pid 43 cannot be read."""
    root = tmp_path / "root"
    root.mkdir()
    used, idle = make(root, "pt1"), make(root, "pt2")
    proc = fake_proc(tmp_path, used)
    (proc / "43" / "fd").mkdir(parents=True)
    (proc / "43" / "cwd").symlink_to(idle)
    denied(monkeypatch, "readlink", "43/cwd")
    assert run(root, proc=proc) == (0, [f"kept: in use by pid 42 {used}", f"delete {idle}",
                                        "1 processes unreadable"])
    assert used.exists() and not idle.exists()


@pytest.mark.parametrize("owner", [os.getuid() + 1, 0], ids=["another-user", "root-non-dumpable"])
def test_sweep_the_owner_of_the_proc_folder_decides_whose_process_it_is(tmp_path, monkeypatch, fake_proc_pid, owner):
    """The rule of the README (rework round 2, owner option B): only a process whose /proc/<pid> folder the runner
    user owns is looked at. A process of another user, or a non-dumpable one whose folder the kernel gives to
    root, is not seen, so its cwd does not keep an old folder."""
    root = tmp_path / "root"
    root.mkdir()
    folder = make(root, "pt1")
    proc = fake_proc(tmp_path, folder)
    real = os.lstat

    def owned(path, *a, **k):
        s = real(path, *a, **k)
        if not matches_path_tail(path, "proc/42"):
            return s
        return os.stat_result((s.st_mode, s.st_ino, s.st_dev, s.st_nlink, owner, s.st_gid, s.st_size,
                               int(s.st_atime), int(s.st_mtime), int(s.st_ctime)))

    monkeypatch.setattr(scratch.os, "lstat", owned)
    assert run(root, proc=proc) == (0, [f"delete {folder}"]) and not folder.exists()


def test_sweep_a_gone_fd_list_still_reads_the_cwd(tmp_path, monkeypatch, fake_proc_pid):
    root = tmp_path / "root"
    root.mkdir()
    folder = make(root, "pt1")
    proc = fake_proc(tmp_path, folder)
    denied(monkeypatch, "listdir", "42/fd", FileNotFoundError)
    assert run(root, proc=proc) == (0, [f"kept: in use by pid 42 {folder}"]) and folder.exists()


@pytest.mark.parametrize("name, tail", [("listdir", "42/fd"), ("readlink", "42/cwd")])
def test_sweep_a_process_that_ends_during_the_scan_is_skipped(tmp_path, monkeypatch, fake_proc_pid, name, tail):
    root = tmp_path / "root"
    root.mkdir()
    folder = make(root, "pt1")
    proc = fake_proc(tmp_path, tmp_path / "elsewhere")
    denied(monkeypatch, name, tail, FileNotFoundError)
    assert run(root, proc=proc) == (0, [f"delete {folder}"]) and not folder.exists()


@needs_proc
def test_sweep_keeps_a_folder_whose_file_goes_during_the_walk(tmp_path, monkeypatch):
    folder = make(tmp_path, "pt1")
    real = os.lstat

    def gone(path, *a, **k):
        if str(path).endswith("f.txt"):
            raise FileNotFoundError(2, "No such file or directory")
        return real(path, *a, **k)

    monkeypatch.setattr(scratch.os, "lstat", gone)
    lines = []
    code = scratch.sweep(tmp_path, out=lines.append)
    monkeypatch.undo()
    assert (code, host_free(lines)) == (0, [f"kept: younger {folder}"]) and folder.exists()
