"""wb deploy <commit>: bring the runner clone (runner.ROOT) to a commit of origin/main, then check it.

The whole command holds the deploy lock (run.deploy_lock). It refuses, with no change to HEAD, the index or the work
tree, unless the clone is on main with no local changes and the commit is a fast-forward on origin/main. After the
merge it runs wb doctor and the changed test files. A FAIL prints how to go back and never goes back by itself.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import signal
import subprocess
import sys

import runner
from runner import proc
from wb import deliver, gate, guard, push, run

COMMIT = re.compile(r"[0-9a-fA-F]{7,40}")
TEST_FILE = re.compile(r"tests/(?:[^/]+/)*test_[^/]*\.py")  # tests/**/test_*.py: ** is 0 or more folders
SUMMARY = re.compile(r"=* ?(?:[0-9]+ [a-z]+(?:, )?)+ in [0-9.]+s(?: \([0-9:]+\))? ?=*")  # the summary line of pytest
COLOUR = re.compile(r"\x1b\[[0-9;]*m")  # an ANSI colour code: PY_COLORS=1 or FORCE_COLOR colours the summary
SECONDS = 1800
SELECT = """
import os, sys, pytest
norm = lambda p: os.path.normcase(os.path.abspath(p))
want = {norm(a) for a in sys.argv[1:]}
dirs = {norm("tests")}
for p in want:
    d = os.path.dirname(p)
    while d not in dirs:
        dirs.add(d)
        up = os.path.dirname(d)
        if up == d:
            break
        d = up
seen = set()
class Select:
    @pytest.hookimpl(wrapper=True)
    def pytest_load_initial_conftests(self, early_config):
        ns = early_config.known_args_namespace  # the anchors of the early conftests: the files, not tests/test*
        old, ns.file_or_dir = ns.file_or_dir, sorted(want)
        try:
            return (yield)
        finally:
            ns.file_or_dir = old
    def pytest_ignore_collect(self, collection_path, config):
        p = norm(collection_path)
        if collection_path.is_dir():
            return p not in dirs
        if p in want:
            return False
        return None if collection_path.name in ("conftest.py", "__init__.py") else True
    @pytest.hookimpl(wrapper=True)
    def pytest_collect_file(self, file_path, parent):
        got = yield
        p = norm(file_path)
        if p in want:
            if not any(isinstance(n, pytest.Module) for n in got):  # python_files skips it: a wanted file runs
                got = [*got, parent.ihook.pytest_pycollect_makemodule(module_path=file_path, parent=parent)]
            seen.add(p)
        return got
code = pytest.main(["-q", "-p", "no:cacheprovider", "tests"], plugins=[Select()])
missing = [a for a in sys.argv[1:] if norm(a) not in seen]
for a in missing:
    print(f"ERROR: not collected: {a}")
sys.exit(code or (4 if missing else 0))
""".strip()


class Refuse(Exception):
    """WB: DEPLOY REFUSE - <the text>; nothing changed."""


def child(argv: list[str], root) -> tuple[int | None, str]:
    """(the exit code, None after a timeout or a crash; stdout and stderr together) of 1 check after the merge.
    It runs in a group of its own: a timeout or an interrupt kills the whole tree (proc.kill_tree), so no process
    outlives the lock."""
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if proc.WINDOWS else {"start_new_session": True}
    try:
        p = subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", **group)
    except OSError as e:
        return None, str(e)
    job = None
    try:
        try:
            job = proc._job(p)
            out = p.communicate(timeout=SECONDS)[0]
            result = p.returncode, out
        except subprocess.TimeoutExpired:
            proc.kill_tree(p, job)
            try:
                out = p.communicate(timeout=min(SECONDS, 10))[0]  # the output until the kill
            except subprocess.TimeoutExpired as e:  # a process out of the group holds the pipe: no wait for it
                out = e.output
                p.wait()
            result = None, out.decode("utf-8", "replace") if isinstance(out, bytes) else out or ""
    except BaseException:  # an interrupt: the tree is dead and reaped and the job closed before the lock is free
        with _held():
            try:
                proc.kill_tree(p, job)
                p.wait()
            finally:
                _close(job)
        raise
    _close(job)
    return result


def _close(job) -> None:
    if job is not None:
        proc._kernel32().CloseHandle(job)


@contextlib.contextmanager
def _held():
    """A Ctrl-C in the block is dropped: the cleanup of an interrupt ends before the lock is free, and the first
    interrupt is raised. Only the main thread can hold SIGINT."""
    try:
        old, held = signal.signal(signal.SIGINT, signal.SIG_IGN), True
    except ValueError:  # not the main thread
        old, held = None, False
    try:
        yield
    finally:
        if held:  # None: a handler that Python did not set; the default is the nearest
            signal.signal(signal.SIGINT, signal.SIG_DFL if old is None else old)


def deploy(cfg: dict, commit: str) -> int:
    try:
        if not COMMIT.fullmatch(commit):
            raise Refuse("the commit must be 7 to 40 hex characters")
        if run.deploy_lock_path() is None:  # the UsageError of run.deploy_lock: a REFUSE here, exit 1
            raise Refuse("the code root is not a git clone: no deploy")
        try:
            with run.deploy_lock(cfg):
                return _locked(cfg, commit, runner.ROOT)
        except run.Deploying:  # before Busy: it is a Busy whose text names no deploy
            raise Refuse("another deploy, a run start or an approval holds the deploy lock: start again when it ends")
        except run.Busy as e:
            raise Refuse(str(e))
    except Refuse as e:
        print(f"WB: DEPLOY REFUSE - {e}")
        return 1


def _locked(cfg: dict, commit: str, root) -> int:
    clean = lambda text: " ".join(str(text).split())[-400:]  # noqa: E731 (the token is not read yet)

    def git(*args: str, env=None, codes=(0,), text=True) -> subprocess.CompletedProcess:
        """codes: the exits that return; any other refuses. None: each exit returns."""
        argv = [*guard.GIT, "-c", "core.quotePath=false", *args]  # a path as it is, not quoted
        kw = {"text": True, "encoding": "utf-8", "errors": "replace"} if text else {}
        try:
            r = subprocess.run(argv, cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                               timeout=600, **kw)
        except (subprocess.TimeoutExpired, OSError) as e:
            r = subprocess.CompletedProcess(argv, -1, "" if text else b"",
                                            str(e) if text else str(e).encode("utf-8", "replace"))
        if codes is not None and r.returncode not in codes:
            err = r.stderr if text else r.stderr.decode("utf-8", "replace")
            out = r.stdout if text else r.stdout.decode("utf-8", "replace")
            raise Refuse(f"git {args[0]} failed: {clean(err.strip() or out.strip())}")
        return r

    r = git("symbolic-ref", "-q", "HEAD", codes=(0, 1))
    if r.returncode or r.stdout.strip() != "refs/heads/main":
        raise Refuse("the runner clone is not on main")
    changed = git("status", "--porcelain", "--untracked-files=no").stdout.splitlines()
    if changed:
        raise Refuse(f"the runner clone has local changes: {' '.join(line[3:] for line in changed[:3])}")
    try:
        env, clean = push.git_env(cfg)
    except push.PushError as e:
        raise Refuse(f"no push token: {e}") from None
    except UnicodeError:  # no byte of the file in the text
        raise Refuse("no push token: the push token file is not UTF-8") from None
    try:
        owner, name = push.repo(root)
    except push.PushError as e:
        raise Refuse(f"no usable origin: {e}") from None
    r = git("fetch", "-q", "--no-tags", f"{push.GITHUB}/{owner}/{name}.git",
            "+refs/heads/main:refs/remotes/origin/main", env=env, codes=None)
    if r.returncode:
        raise Refuse(f"the fetch failed: {clean(r.stderr.strip() or r.stdout.strip())}")
    r = git("rev-parse", "--verify", "-q", f"{commit}^{{commit}}", codes=None)
    if r.returncode or not r.stdout.startswith(commit.lower()):  # a tag or branch of that name is no sha
        raise Refuse(f"unknown commit {commit}")
    sha, head = r.stdout.strip(), git("rev-parse", "HEAD").stdout.strip()
    if git("merge-base", "--is-ancestor", sha, "refs/remotes/origin/main", codes=(0, 1)).returncode:
        raise Refuse(f"{sha[:12]} is not on origin/main")
    if sha == head:
        print(f"WB: DEPLOY OK {sha[:12]} - already there")
        return 0
    if git("merge-base", "--is-ancestor", head, sha, codes=(0, 1)).returncode:
        raise Refuse(f"{sha[:12]} is no fast-forward of {head[:12]}")

    quoted = shlex.quote(str(root)) if os.name == "posix" else subprocess.list2cmdline([str(root)])
    span, back = f"{head[:12]}..{sha[:12]}", f"to go back: git -C {quoted} reset --keep {head}"
    r = git("merge", "--ff-only", "--no-overwrite-ignore", sha, codes=None)
    if r.returncode:
        last = next((line for line in reversed((r.stderr.strip() or r.stdout).splitlines()) if line.strip()), "")
        print(back)
        print(f"WB: DEPLOY FAIL {span} - the merge failed: {clean(last)}")
        return 1

    def decode(path: bytes) -> str:
        try:
            return os.fsdecode(path)
        except UnicodeDecodeError:
            return path.decode("utf-8", "replace")

    doctor_code, doctor_out = child([sys.executable, "-m", "wb", "doctor"], root)
    r = git("diff", "--name-only", "-z", "--diff-filter=d", head, sha, codes=None, text=False)  # d: not the deleted files
    files = ([f for p in r.stdout.split(b"\0") if p and TEST_FILE.fullmatch(f := decode(p))]
             if r.returncode == 0 else None)  # -z: no quotes; bytes keep CR and non-UTF-8
    tests_code, tests_out, result = 0, clean(r.stderr.decode("utf-8", "replace")) if r.returncode else "", None
    if files:
        tests_code, tests_out = child([sys.executable, "-c", SELECT, *files], root)
        summary = next((s for line in reversed(tests_out.splitlines())
                        if SUMMARY.fullmatch(s := COLOUR.sub("", line).strip())), "")
        try:  # a signal (exit < 0) is a crash: no result
            result = gate.counts("python", summary)[:2] if tests_code is not None and tests_code >= 0 else None
        except deliver.Stop:  # no count: exit 0 is all skipped, else no result
            result = (0, 0) if tests_code == 0 else None
    tests = ("tests none" if files == [] else "tests no result" if result is None
             else f"tests {result[0]} passed, {result[1]} failed")
    doctor_failed = doctor_code != 0
    tests_failed = files != [] and (result is None or result[1] > 0 or tests_code != 0)
    if not doctor_failed and not tests_failed:
        print(f"WB: DEPLOY OK {span} - {tests}; doctor ok")
        return 0
    for failed, out in ((doctor_failed, doctor_out), (tests_failed, tests_out)):
        if failed:
            for line in out.splitlines()[-40:]:
                print(clean(line))
    print(back)
    what = " and ".join(w for w, failed in (("doctor", doctor_failed), ("tests", tests_failed)) if failed)
    print(f"WB: DEPLOY FAIL {span} - {what}; {tests}; doctor {'fail' if doctor_failed else 'ok'}")
    return 1
