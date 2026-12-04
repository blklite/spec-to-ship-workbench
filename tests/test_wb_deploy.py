"""wb deploy <commit> brings the runner clone to a commit of origin/main and checks it.

origin is a local bare repo (push.GITHUB points at its parent folder); runner.ROOT is a clone of it; the 2 children
(wb doctor and pytest) are fakes of deploy.child."""

from __future__ import annotations

import contextlib
import os
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

import runner
from runner import proc
from wb import deploy, push, run, state
from wb.cli import main
from wb_fakes import ORIGIN, git, make_cfg

ROOT = Path(__file__).resolve().parent.parent
REAL_CHILD = deploy.child
BASE = {".gitignore": "config/workbench.toml\n", "README.md": "r\n", "tests/conftest.py": "",
        "tests/test_b.py": "def test_b(): pass\n"}


class Children:
    """The fake of deploy.child: each argv it got, and the result of the doctor and of pytest."""

    def __init__(self, doctor=(0, "DOCTOR: OK\n"), tests=(0, "1 passed in 0.1s\n")):
        self.calls, self.doctor, self.tests = [], doctor, tests

    def __call__(self, argv, root):
        assert root == runner.ROOT and argv[0] == sys.executable
        self.calls.append(argv[1:])
        return self.doctor if argv[1:3] == ["-m", "wb"] else self.tests


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    remote = tmp_path / "remote" / "example" / "widget.git"
    remote.mkdir(parents=True)
    git(remote, "init", "-q", "--bare", "-b", "main")
    dev = tmp_path / "dev"
    dev.mkdir()
    git(dev, "init", "-q", "-b", "main")
    git(dev, "remote", "add", "origin", str(remote))
    c = {"cfg": cfg, "personas": personas, "remote": remote, "dev": dev, "tmp": tmp_path}
    c["base"] = land(c, BASE)
    root = tmp_path / "runner"
    git(tmp_path, "clone", "-q", str(remote), str(root))
    git(root, "remote", "set-url", "origin", ORIGIN)
    monkeypatch.setattr(runner, "ROOT", root)
    monkeypatch.setattr(push, "GITHUB", (tmp_path / "remote").as_posix())
    token = "wbtest" + uuid.uuid4().hex  # built at run time: no file holds it
    tf = tmp_path / "secrets" / "push-token"
    tf.parent.mkdir()
    tf.write_text(token + "\n", encoding="utf-8")
    os.chmod(tf, 0o600)
    cfg["delivery"]["push_token_file"] = str(tf)
    c.update(root=root, token=token, token_file=tf, children=Children())
    monkeypatch.setattr(deploy, "child", c["children"])
    return c


def land(c, files: dict, force=False) -> str:
    """A commit on origin/main that writes each file (None: deletes it); its sha."""
    for name, text in files.items():
        path = c["dev"] / name
        if text is None:
            git(c["dev"], "rm", "-q", name)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        git(c["dev"], "add", *(["-f"] if force else []), name)
    git(c["dev"], "commit", "-q", "-m", "change")
    git(c["dev"], "push", "-q", "origin", "main")
    return git(c["dev"], "rev-parse", "HEAD")


def head(c) -> str:
    return git(c["root"], "rev-parse", "HEAD")


def wb_deploy(c, capsys, commit) -> tuple[int, list[str]]:
    code = main(["deploy", commit], cfg=c["cfg"], personas=c["personas"])
    return code, capsys.readouterr().out.splitlines()


@pytest.mark.parametrize("change, pytest_files, tests", [
    ({"tests/test_a.py": "x\n", "tests/test_b.py": None, "tests/conftest.py": "# c\n", "tests/sub/test_c.py": "y\n",
      "wb_x.py": "", "test_top.py": "", "tests/test_\u00e9.py": "z\n"},
     ["tests/sub/test_c.py", "tests/test_a.py", "tests/test_\u00e9.py"], "tests 1 passed, 0 failed"),
    ({"tests/conftest.py": "# c\n", "tests/test_b.py": None}, None, "tests none"),
], ids=["changed-tests", "no-changed-test"])
def test_deploy_fast_forwards_and_runs_only_changed_tests(ctx, capsys, change, pytest_files, tests):
    """AC 1."""
    old, new = ctx["base"], land(ctx, change)
    code, out = wb_deploy(ctx, capsys, new)
    assert (code, out) == (0, [f"WB: DEPLOY OK {old[:12]}..{new[:12]} - {tests}; doctor ok"])
    assert head(ctx) == new and git(ctx["root"], "status", "--porcelain") == ""
    expected = [["-m", "wb", "doctor"]]
    if pytest_files:
        expected.append(["-c", deploy.SELECT, *pytest_files])
    assert ctx["children"].calls == expected


def test_deploy_of_the_head_is_already_there(ctx, capsys):
    """AC 1: the commit of HEAD prints OK and runs no check; a short upper-case sha works."""
    code, out = wb_deploy(ctx, capsys, ctx["base"][:9].upper())
    assert (code, out, ctx["children"].calls) == (0, [f"WB: DEPLOY OK {ctx['base'][:12]} - already there"], [])


def test_child_returns_the_exit_and_the_output(tmp_path, monkeypatch):
    """The real child: its exit and output, the output until a timeout, and a program that does not start."""
    real = deploy.child
    assert real([sys.executable, "-c", "import sys; print('out'); sys.exit(3)"], tmp_path) == (3, "out\n")
    monkeypatch.setattr(deploy, "SECONDS", 1)
    code, out = real([sys.executable, "-c", "import time; print('so far', flush=True); time.sleep(30)"], tmp_path)
    assert (code, out) == (None, "so far\n")
    assert real([str(tmp_path / "none")], tmp_path)[0] is None


def _hold(fd_path: Path, stack):
    fd = os.open(fd_path, os.O_RDWR | os.O_CREAT, 0o600)
    stack.callback(os.close, fd)
    state.lock_fd(fd, wait=False)


def _no_clone(c, mp, stack):
    mp.setattr(run, "deploy_lock_path", lambda: None)


def _run_active(c, mp, stack):
    folder = state.home(c["cfg"]) / "7"
    folder.mkdir(parents=True)
    _hold(folder / "run.flock", stack)


def _changes(c, mp, stack):
    for name in BASE:
        (c["root"] / name).write_text("changed\n", encoding="utf-8")


def _side_commit(c, mp, stack):
    return git(c["root"], "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "side")


def _ahead(c, mp, stack):
    ahead = land(c, {"README.md": "2\n"})
    git(c["root"], "fetch", "-q", str(c["remote"]), "main")
    git(c["root"], "merge", "-q", "--ff-only", ahead)
    return c["base"]


REFUSALS = {  # name: (setup, the commit, the reason; {} is replaced: head12, sha12, path)
    "not-hex": (None, "xyz1234", "the commit must be 7 to 40 hex characters"),
    "6-hex": (None, "abcdef", "the commit must be 7 to 40 hex characters"),
    "41-hex": (None, "a" * 41, "the commit must be 7 to 40 hex characters"),
    "no-clone": (_no_clone, None, "the code root is not a git clone: no deploy"),
    "deploying": (lambda c, mp, stack: stack.enter_context(run.deploy_lock(c["cfg"])), None,
                  "another deploy, a run start or an approval holds the deploy lock: start again when it ends"),
    "run-active": (_run_active, None, "a run is active: 7"),
    "detached": (lambda c, mp, stack: git(c["root"], "checkout", "-q", "--detach"), None,
                 "the runner clone is not on main"),
    "other-branch": (lambda c, mp, stack: git(c["root"], "checkout", "-q", "-b", "side"), None,
                     "the runner clone is not on main"),
    "local-changes": (_changes, None, "the runner clone has local changes: .gitignore README.md tests/conftest.py"),
    "token-mode": (lambda c, mp, stack: os.chmod(c["token_file"], 0o644), None,
                   "no push token: the push token file must have mode 0600: {path}"),
    "token-bytes": (lambda c, mp, stack: c["token_file"].write_bytes(b"\xff\xfetoken\n") and None, None,
                    "no push token: the push token file is not UTF-8"),
    "origin": (lambda c, mp, stack: git(c["root"], "remote", "set-url", "origin", "https://example.com/o/r.git"),
               None, "no usable origin: origin of the work folder is not a GitHub repository"),
    "unknown": (None, "deadbeef1", "unknown commit deadbeef1"),
    "tag-name": (lambda c, mp, stack: git(c["root"], "tag", "0123abc", c["base"]), "0123abc",
                 "unknown commit 0123abc"),
    "not-on-main": (_side_commit, None, "{sha12} is not on origin/main"),
    "no-fast-forward": (_ahead, None, "{sha12} is no fast-forward of {head12}"),
    "git-failed": (lambda c, mp, stack: (c["root"] / ".git" / "index").write_bytes(b"bad index") and None, None,
                   "git status failed: "),
}


@pytest.mark.parametrize("name", REFUSALS)
def test_deploy_refuses(ctx, capsys, monkeypatch, name):
    """AC 2: each refusal of Decided 3, its exact line, exit 1, the same HEAD and no check."""
    if name == "token-mode" and os.name != "posix":
        pytest.skip("the mode check is POSIX only")
    setup, commit, reason = REFUSALS[name]
    new = land(ctx, {"tests/test_a.py": "x\n"})
    with contextlib.ExitStack() as stack:
        given = setup(ctx, monkeypatch, stack) if setup else None
        before = git(ctx["root"], "rev-parse", "HEAD")
        commit = commit or given or new
        code, out = wb_deploy(ctx, capsys, commit)
    reason = reason.format(head12=git(ctx["root"], "rev-parse", "HEAD")[:12], sha12=commit[:12],
                           path=ctx["token_file"])
    assert code == 1 and len(out) == 1 and out[0].startswith(f"WB: DEPLOY REFUSE - {reason}"), out
    if not reason.endswith(": "):
        assert out[0] == f"WB: DEPLOY REFUSE - {reason}"
    assert head(ctx) == before and ctx["children"].calls == []


def test_local_files_keep_their_bytes(ctx, capsys):
    """AC 3: an ignored config and an untracked .bak file stay after an OK deploy and after a merge that git refuses
    because the commit tracks the config."""
    config = ctx["root"] / "config"
    config.mkdir()
    files = {config / "workbench.toml": b"[local]\nkey = 1\n", config / "x.bak-1": b"old\x00bytes"}
    for path, data in files.items():
        path.write_bytes(data)
    old, new = ctx["base"], land(ctx, {"README.md": "2\n"})
    assert wb_deploy(ctx, capsys, new)[0] == 0 and head(ctx) == new
    assert {p: p.read_bytes() for p in files} == files
    tracked = land(ctx, {"config/workbench.toml": "[tracked]\n"}, force=True)
    code, out = wb_deploy(ctx, capsys, tracked)
    assert (code, out) == (1, [f"to go back: git -C {ctx['root']} reset --keep {new}",
                               f"WB: DEPLOY FAIL {new[:12]}..{tracked[:12]} - the merge failed: Aborting"])
    assert head(ctx) == new and {p: p.read_bytes() for p in files} == files


IMPORT_ERROR = "ImportError while importing 'tests/test_case 1 passed.py'"  # count-like text, no summary line
COLOURED = ("\x1b[31m= \x1b[1;31m1 failed\x1b[0m, \x1b[32m2 passed\x1b[0m\x1b[31m in 0.05s\x1b[0m"
            "\x1b[31m =\x1b[0m")  # PY_COLORS=1 or FORCE_COLOR: pytest colours its summary line
DOCTOR_FAIL = (1,"".join(f"doctor line {i}\n" for i in range(1, 51)))
FAILURES = {  # name: (doctor, pytest, the end of the FAIL line, the tail lines before the go-back line)
    "tests": ((0, "DOCTOR: OK\n"), (1, "F.\nFAILED t - x\n1 failed, 1 passed in 1s\n"),
              "tests; tests 1 passed, 1 failed; doctor ok", ["F.", "FAILED t - x", "1 failed, 1 passed in 1s"]),
    "errors": ((0, "DOCTOR: OK\n"), (1, "1 passed, 2 errors in 1s\n"), "tests; tests 1 passed, 2 failed; doctor ok",
               ["1 passed, 2 errors in 1s"]),
    "doctor": (DOCTOR_FAIL, (0, "2 passed in 1s\n"), "doctor; tests 2 passed, 0 failed; doctor fail",
               [f"doctor line {i}" for i in range(11, 51)]),
    "both": ((None, "DOCTOR: ok config\n"), (1, "1 failed in 1s\n"), "doctor and tests; tests 0 passed, 1 failed;"
             " doctor fail", ["DOCTOR: ok config", "1 failed in 1s"]),
    "no-summary": ((0, "DOCTOR: OK\n"), (4, "ERROR: file or directory not found\n"),
                   "tests; tests no result; doctor ok", ["ERROR: file or directory not found"]),
    "timeout": ((0, "DOCTOR: OK\n"), (None, "1 passed in 1s\n"), "tests; tests no result; doctor ok",
                ["1 passed in 1s"]),
    "no-tests-ran": ((0, "DOCTOR: OK\n"), (5, "no tests ran in 0.01s\n"), "tests; tests no result; doctor ok",
                     ["no tests ran in 0.01s"]),
    "exit-only": ((0, "DOCTOR: OK\n"), (3, "2 passed in 1s\nINTERNALERROR> x\n"),
                  "tests; tests 2 passed, 0 failed; doctor ok", ["2 passed in 1s", "INTERNALERROR> x"]),
    "signal": ((0, "DOCTOR: OK\n"), (-9, "1 passed in 1s\n"), "tests; tests no result; doctor ok", ["1 passed in 1s"]),
    "no-summary-line": ((0, "DOCTOR: OK\n"), (2, f"{IMPORT_ERROR}\n"), "tests; tests no result; doctor ok",
                        [IMPORT_ERROR]),
    "coloured": ((0, "DOCTOR: OK\n"), (1, f"{COLOURED}\n"), "tests; tests 2 passed, 1 failed; doctor ok", [COLOURED]),
}


@pytest.mark.parametrize("name", FAILURES)
def test_failure_prints_go_back_and_keeps_head(ctx, capsys, name):
    """AC 4: the tail of each failed child, the go-back line, the FAIL line; the new HEAD stays."""
    doctor, tests, end, tail = FAILURES[name]
    ctx["children"].doctor, ctx["children"].tests = doctor, tests
    old, new = ctx["base"], land(ctx, {"tests/test_a.py": "x\n"})
    code, out = wb_deploy(ctx, capsys, new)
    assert (code, out) == (1, [*tail, f"to go back: git -C {ctx['root']} reset --keep {old}",
                               f"WB: DEPLOY FAIL {old[:12]}..{new[:12]} - {end}"])
    assert head(ctx) == new


def test_all_skipped_is_no_failure(ctx, capsys):
    """AC 4: a pytest exit 0 with only skipped tests counts 0 passed, 0 failed."""
    ctx["children"].tests = (0, "ss\n2 skipped in 0.1s\n")
    old, new = ctx["base"], land(ctx, {"tests/test_a.py": "x\n"})
    assert wb_deploy(ctx, capsys, new) == (0, [f"WB: DEPLOY OK {old[:12]}..{new[:12]} - tests 0 passed, 0 failed;"
                                                " doctor ok"])


def test_fetch_error_hides_the_token(ctx, capsys, monkeypatch):
    """AC 5: a fetch error whose text holds the token prints *** in its place."""
    monkeypatch.setattr(push, "GITHUB", (ctx["tmp"] / "gone" / ctx["token"]).as_posix())
    code = main(["deploy", land(ctx, {"README.md": "2\n"})], cfg=ctx["cfg"], personas=ctx["personas"])
    out, err = capsys.readouterr()
    assert code == 1 and ctx["token"] not in out + err
    assert out.startswith("WB: DEPLOY REFUSE - the fetch failed: ") and "***" in out


def test_deploy_docs():
    """AC 6: the command list, cli.__doc__ and the deploy row of wb/README.md."""
    from wb import cli

    text = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    commands = text.split("\n## Commands\n", 1)[1].split("\n## ", 1)[0]
    assert "\npython -m wb deploy <commit>\n" in commands and "\n    python -m wb deploy <commit>\n" in cli.__doc__
    row = next(line for line in text.splitlines() if line.startswith("| `deploy` |"))
    for need in ("`.git/wb-deploy.flock`", "`WB: DEPLOY OK <old12>..<new12> - tests <passed> passed, <failed> failed;"
                 " doctor ok`", "`WB: DEPLOY OK <sha12> - already there`", "`WB: DEPLOY FAIL <old12>..<new12> -",
                 "`to go back: git -C <root> reset --keep <old sha40>`", "`WB: DEPLOY REFUSE - <reason>`",
                 "exit 0", "exit 1", "connect again", "A usage error of argparse or of the config exits 2",
                 "a commit that is not 7 to 40 hex characters is a `WB: DEPLOY REFUSE` line (exit 1)"):
        assert need in row, need
    assert "A bad argument or config is a usage error" not in row  # a bad commit is a REFUSE, not a usage error


@pytest.mark.skipif(os.name != "posix", reason="a tab or a quote is no part of a Windows file name")
def test_quoted_test_file_names_run(ctx, capsys):
    """Review: git quotes a path with a tab or a double quote even with core.quotePath=false; -z gives it as it is."""
    names = ["tests/test_q\"1.py", "tests/test_t\t2.py"]
    old, new = ctx["base"], land(ctx, dict.fromkeys(names, "x\n"))
    assert wb_deploy(ctx, capsys, new) == (0, [f"WB: DEPLOY OK {old[:12]}..{new[:12]} - tests 1 passed, 0 failed;"
                                                " doctor ok"])
    assert sorted(ctx["children"].calls[1][2:]) == sorted(names)


def test_fetch_signs_in_with_the_token_env(ctx, capsys, monkeypatch):
    """Review: the fetch uses the env of push.git_env; here only that env maps the GitHub prefix to the origin."""
    real, fake, git_env = push.GITHUB, (ctx["tmp"] / "nohost").as_posix(), push.git_env

    def env_with_url(cfg, **kw):
        env, clean = git_env(cfg, **kw)
        n = int(env["GIT_CONFIG_COUNT"])
        env.update({"GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": f"url.{real}/.insteadOf",
                    f"GIT_CONFIG_VALUE_{n}": f"{fake}/"})
        return env, clean
    monkeypatch.setattr(push, "GITHUB", fake)
    monkeypatch.setattr(push, "git_env", env_with_url)
    old, new = ctx["base"], land(ctx, {"README.md": "2\n"})
    assert wb_deploy(ctx, capsys, new) == (0, [f"WB: DEPLOY OK {old[:12]}..{new[:12]} - tests none; doctor ok"])


@pytest.mark.skipif(os.name != "posix", reason="the go-back line is quoted for a POSIX shell")
def test_go_back_line_quotes_the_root(ctx, capsys, monkeypatch):
    """Review: a root with a space and a quote gives a go-back line that a shell splits right."""
    root = ctx["tmp"] / "run ner's"
    git(ctx["tmp"], "clone", "-q", str(ctx["remote"]), str(root))
    git(root, "remote", "set-url", "origin", ORIGIN)
    monkeypatch.setattr(runner, "ROOT", root)
    ctx["children"].doctor = (1, "bad\n")
    old, new = ctx["base"], land(ctx, {"README.md": "2\n"})
    code, out = wb_deploy(ctx, capsys, new)
    assert code == 1 and shlex.split(out[-2]) == ["to", "go", "back:", "git", "-C", str(root), "reset", "--keep", old]


def test_child_timeout_kills_the_grandchild(tmp_path, monkeypatch):
    """Review: after a timeout no process of the check runs on; here a grandchild that writes a file."""
    beat = tmp_path / "beat"
    grand = f"import time\nwhile True:\n    open({str(beat)!r}, 'a').write('.')\n    time.sleep(0.05)\n"
    parent = (f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {grand!r}],"
              " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); time.sleep(30)")
    monkeypatch.setattr(deploy, "SECONDS", 1)
    assert deploy.child([sys.executable, "-c", parent], tmp_path)[0] is None
    time.sleep(0.5)
    size = beat.stat().st_size
    time.sleep(0.5)
    assert beat.stat().st_size == size


@pytest.mark.skipif(os.name != "posix", reason="start_new_session is POSIX only")
def test_child_timeout_does_not_wait_for_a_pipe_out_of_the_group(tmp_path, monkeypatch):
    """A process that left the group of the check and holds its pipe does not hold the deploy after the kill."""
    parent = ("import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'],"
              " start_new_session=True); time.sleep(30)")
    monkeypatch.setattr(deploy, "SECONDS", 1)
    start = time.monotonic()
    assert deploy.child([sys.executable, "-c", parent], tmp_path)[0] is None
    assert time.monotonic() - start < 5


def test_child_runs_bracket_names(tmp_path):
    """AC 2: SELECT runs bracket names and norecursedirs paths, loads tests/conftest.py, skips other files and
    unwanted folder conftests."""
    (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8")
    files = {
        "tests/conftest.py": "import pytest\nshared_val = pytest.fixture(lambda: 7)\n",
        "tests/test_case[1].py": "def test_bracket(shared_val): assert shared_val == 7\n",
        "tests/sub[2]/test_x.py": "def test_sub_bracket(): pass\n",
        "tests/build/test_b.py": "def test_in_norecursedirs(): pass\n",
        "tests/test_other.py": "def test_fail(): assert False\n",
        "tests/unwanted/conftest.py": "raise RuntimeError('unwanted conftest loaded')\n",
        "tests/unwanted/test_u.py": "def test_u(): assert False\n",
    }
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    wanted = ["tests/test_case[1].py", "tests/sub[2]/test_x.py", "tests/build/test_b.py"]
    code, out = deploy.child([sys.executable, "-c", deploy.SELECT, *wanted], tmp_path)
    assert code == 0 and "3 passed" in out, (code, out)


@pytest.mark.parametrize("kind", ["cr", "byte"])
def test_cr_and_byte_names_run(ctx, capsys, kind):
    """AC 1: git diff -z as bytes keeps CR and non-UTF-8 names as themselves."""
    if kind == "cr" and os.name != "posix":
        pytest.skip("a CR is no part of a Windows file name")
    if kind == "byte" and sys.platform in ("darwin", "win32"):
        pytest.skip("macOS and Windows reject non-UTF-8 file names")
    name = "tests/test_cr\rname.py" if kind == "cr" else os.fsdecode(b"tests/test_\xffname.py")
    old, new = ctx["base"], land(ctx, {name: "def test_x(): pass\n"})
    assert wb_deploy(ctx, capsys, new) == (0, [f"WB: DEPLOY OK {old[:12]}..{new[:12]} - tests 1 passed, 0 failed;"
                                                " doctor ok"])
    assert ctx["children"].calls[1] == ["-c", deploy.SELECT, name]


def test_failed_diff_decodes_stderr_and_redacts(ctx, capsys, monkeypatch):
    """AC 1: a failed bytes diff still gives tests no result, with stderr decoded utf-8/replace through clean."""
    real_run = subprocess.run

    def fail_diff(argv, *args, **kw):
        if "diff" in argv:
            assert not kw.get("text"), "diff must run with bytes output"
            return subprocess.CompletedProcess(argv, 128, b"", f"fatal: {ctx['token']} ".encode() + b"\xff\n")
        return real_run(argv, *args, **kw)

    monkeypatch.setattr(subprocess, "run", fail_diff)
    old, new = ctx["base"], land(ctx, {"tests/test_a.py": "def test_a(): pass\n"})
    code, out = wb_deploy(ctx, capsys, new)
    assert code == 1 and ctx["token"] not in "\n".join(out)
    assert out == ["fatal: *** \ufffd", f"to go back: git -C {ctx['root']} reset --keep {old}",
                   f"WB: DEPLOY FAIL {old[:12]}..{new[:12]} - tests; tests no result; doctor ok"]


def test_strict_fsdecode_falls_back_on_non_utf8_diff_path(ctx, capsys, monkeypatch):
    """Self-review: on Windows os.fsdecode raises UnicodeDecodeError on non-UTF-8 bytes; non-test paths do not crash."""
    real_run, real_fsdecode = subprocess.run, os.fsdecode

    def diff_with_bad_bytes(argv, *args, **kw):
        if "diff" in argv:
            return subprocess.CompletedProcess(argv, 0, b"docs/note_\xff.md\0tests/test_a.py\0", b"")
        return real_run(argv, *args, **kw)

    monkeypatch.setattr(subprocess, "run", diff_with_bad_bytes)
    monkeypatch.setattr(os, "fsdecode", lambda p: p.decode("utf-8") if isinstance(p, bytes) else real_fsdecode(p))
    old, new = ctx["base"], land(ctx, {"tests/test_a.py": "def test_a(): pass\n"})
    assert wb_deploy(ctx, capsys, new) == (0, [f"WB: DEPLOY OK {old[:12]}..{new[:12]} - tests 1 passed, 0 failed;"
                                                " doctor ok"])
    assert ctx["children"].calls[1] == ["-c", deploy.SELECT, "tests/test_a.py"]


def test_child_uses_the_job(tmp_path, monkeypatch):
    """AC 3: child assigns the Windows job, passes it to kill_tree on timeout, and closes it after reap."""
    sentinel, events, procs = object(), [], []
    real_kill = proc.kill_tree

    class Kernel32:
        def CloseHandle(self, handle):
            events.append(("close", handle, procs[-1].returncode is not None if procs else False))

    def fake_job(p):
        procs.append(p)
        events.append(("job", p))
        return sentinel

    def fake_kill(p, job=None):
        events.append(("kill", p, job))
        return real_kill(p)

    monkeypatch.setattr(proc, "_job", fake_job)
    monkeypatch.setattr(proc, "kill_tree", fake_kill)
    monkeypatch.setattr(proc, "_kernel32", Kernel32)
    monkeypatch.setattr(deploy, "SECONDS", 1)

    assert deploy.child([sys.executable, "-c", "print('ok')"], tmp_path) == (0, "ok\n")
    assert events == [("job", procs[-1]), ("close", sentinel, True)]

    events.clear()
    assert deploy.child([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path)[0] is None
    assert events == [("job", procs[-1]), ("kill", procs[-1], sentinel), ("close", sentinel, True)]

    events.clear()
    assert deploy.child([str(tmp_path / "missing-prog")], tmp_path)[0] is None
    assert events == []


def _beat_argv(beat: Path) -> list[str]:
    grand = f"import time\nwhile True:\n    open({str(beat)!r}, 'a').write('.')\n    time.sleep(0.05)\n"
    parent = (f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {grand!r}],"
              " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); time.sleep(30)")
    return [sys.executable, "-c", parent]


def _interrupt_after_beat(beat: Path, seen: list):
    def interrupt(self, *args, **kw):
        seen.append(self)
        time.sleep(0.5)
        deadline = time.monotonic() + 5
        while not (beat.exists() and beat.stat().st_size > 0) and time.monotonic() < deadline:
            time.sleep(0.05)
        raise KeyboardInterrupt
    return interrupt


def test_child_interrupt_kills_the_tree(tmp_path, monkeypatch):
    """AC 4: KeyboardInterrupt in communicate kills the check tree, reaps the child, and re-raises."""
    beat, seen = tmp_path / "beat", []
    monkeypatch.setattr(subprocess.Popen, "communicate", _interrupt_after_beat(beat, seen))
    try:
        with pytest.raises(KeyboardInterrupt):
            deploy.child(_beat_argv(beat), tmp_path)
        assert len(seen) == 1 and seen[0].returncode is not None
        assert beat.exists() and beat.stat().st_size > 0
        time.sleep(0.2)
        size = beat.stat().st_size
        time.sleep(0.5)
        assert beat.stat().st_size == size
    finally:
        if seen and seen[0].poll() is None:
            proc.kill_tree(seen[0])
            seen[0].wait()


def test_deploy_interrupt_frees_the_lock_last(ctx, capsys, monkeypatch):
    """AC 4: on KeyboardInterrupt during a check, deploy kills, reaps and closes the job before unlocking."""
    beat, seen, events, sentinel = ctx["tmp"] / "beat", [], [], object()
    real_lock, real_kill, real_wait = run.deploy_lock, proc.kill_tree, subprocess.Popen.wait

    @contextlib.contextmanager
    def traced_lock(cfg):
        with real_lock(cfg):
            events.append("lock-enter")
            try:
                yield
            finally:
                events.append("lock-exit")

    class Kernel32:
        def CloseHandle(self, handle):
            events.append(("close", handle))

    def traced_kill(p, job=None):
        events.append(("kill", job))
        real_kill(p)
        return "the job kill failed"  # ignored: still waits, closes job and re-raises with no new line

    def traced_wait(self, *args, **kw):
        out = real_wait(self, *args, **kw)
        if seen and self is seen[0]:
            events.append("wait")
        return out

    def interrupt_child(argv, root):
        monkeypatch.setattr(subprocess.Popen, "communicate", _interrupt_after_beat(beat, seen))
        return REAL_CHILD(_beat_argv(beat), root)

    monkeypatch.setattr(run, "deploy_lock", traced_lock)
    monkeypatch.setattr(proc, "_job", lambda p: sentinel)
    monkeypatch.setattr(proc, "kill_tree", traced_kill)
    monkeypatch.setattr(proc, "_kernel32", Kernel32)
    monkeypatch.setattr(subprocess.Popen, "wait", traced_wait)
    monkeypatch.setattr(deploy, "child", interrupt_child)

    new = land(ctx, {"tests/test_a.py": "def test_a(): pass\n"})
    try:
        with pytest.raises(KeyboardInterrupt):
            deploy.deploy(ctx["cfg"], new)
        assert events == ["lock-enter", ("kill", sentinel), "wait", ("close", sentinel), "lock-exit"]
        assert len(seen) == 1 and seen[0].returncode is not None
        assert capsys.readouterr() == ("", "")
        time.sleep(0.2)
        size = beat.stat().st_size
        time.sleep(0.5)
        assert beat.stat().st_size == size
    finally:
        if seen and seen[0].poll() is None:
            real_kill(seen[0])
            real_wait(seen[0])


def _tree(root: Path, files: dict) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def test_select_runs_a_file_that_python_files_excludes(tmp_path):
    """Rework: a python_files setting does not drop a changed file, as an explicit argument did not."""
    _tree(tmp_path, {"pyproject.toml": '[tool.pytest.ini_options]\npython_files = ["check_*.py"]\n',
                     "tests/test_a.py": "def test_a(): assert False\n"})
    code, out = deploy.child([sys.executable, "-c", deploy.SELECT, "tests/test_a.py"], tmp_path)
    assert code == 1 and "1 failed" in out, (code, out)


def test_select_fails_when_a_wanted_file_is_not_collected(tmp_path):
    """Rework: a changed file that pytest never collects fails the check and is named."""
    _tree(tmp_path, {"pyproject.toml": "", "tests/test_a.py": "def test_a(): pass\n"})
    code, out = deploy.child([sys.executable, "-c", deploy.SELECT, "tests/test_a.py", "tests/test_gone.py"],
                             tmp_path)
    assert code == 4 and "1 passed" in out and "not collected: tests/test_gone.py" in out, (code, out)


def test_select_skips_the_conftest_of_an_unwanted_test_folder(tmp_path):
    """Rework: pytest loads the conftest of each tests/test* folder early; SELECT loads only the ancestors."""
    _tree(tmp_path, {"pyproject.toml": "",
                     "tests/conftest.py": "import pytest\nshared_val = pytest.fixture(lambda: 7)\n",
                     "tests/test_unwanted/conftest.py": "raise RuntimeError('unwanted conftest loaded')\n",
                     "tests/test_wanted/conftest.py": "import pytest\nlocal_val = pytest.fixture(lambda: 3)\n",
                     "tests/test_wanted/test_w.py": "def test_w(shared_val, local_val): assert local_val == 3\n",
                     "tests/test_a.py": "def test_a(shared_val): assert shared_val == 7\n"})
    code, out = deploy.child([sys.executable, "-c", deploy.SELECT, "tests/test_a.py", "tests/test_wanted/test_w.py"],
                             tmp_path)
    assert code == 0 and "2 passed" in out, (code, out)


@pytest.mark.skipif(os.name != "posix", reason="start_new_session is POSIX only")
def test_child_reaps_after_a_pipe_out_of_the_group(tmp_path, monkeypatch):
    """Rework: after the inner timeout the child is reaped before child returns (and so before the lock exit)."""
    parent = ("import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'],"
              " start_new_session=True); time.sleep(30)")
    procs = []
    monkeypatch.setattr(proc, "_job", lambda p: procs.append(p))
    monkeypatch.setattr(deploy, "SECONDS", 1)
    assert deploy.child([sys.executable, "-c", parent], tmp_path)[0] is None
    assert len(procs) == 1 and procs[0].returncode is not None


@pytest.mark.skipif(os.name != "posix", reason="a SIGINT to the own process is POSIX only")
def test_child_second_interrupt_does_not_cut_the_cleanup(tmp_path, monkeypatch):
    """Rework: a second Ctrl-C during the kill and the reap waits; the tree is reaped, the job is closed and
    the first interrupt is raised, and the SIGINT handler is restored."""
    import signal

    beat, seen, events, sentinel = tmp_path / "beat", [], [], object()
    real_kill, real_wait = proc.kill_tree, subprocess.Popen.wait
    handler = signal.signal(signal.SIGINT, signal.default_int_handler)  # known: an earlier test may have left another

    class Kernel32:
        def CloseHandle(self, handle):
            events.append("close")

    def second_ctrl_c(p, job=None):
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(0.2)  # a default handler raises here
        events.append("kill")
        return real_kill(p)

    def wait_with_ctrl_c(self, *args, **kw):
        if seen and self is seen[0]:
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.2)
            events.append("wait")
        return real_wait(self, *args, **kw)

    monkeypatch.setattr(subprocess.Popen, "communicate", _interrupt_after_beat(beat, seen))
    monkeypatch.setattr(proc, "_job", lambda p: sentinel)
    monkeypatch.setattr(proc, "kill_tree", second_ctrl_c)
    monkeypatch.setattr(proc, "_kernel32", Kernel32)
    monkeypatch.setattr(subprocess.Popen, "wait", wait_with_ctrl_c)
    try:
        with pytest.raises(KeyboardInterrupt) as e:
            deploy.child(_beat_argv(beat), tmp_path)
        assert e.value.__context__ is None  # the first interrupt, not one raised during the cleanup
        assert events == ["kill", "wait", "close"]
        assert seen[0].returncode is not None
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, handler)
        if seen and seen[0].poll() is None:
            real_kill(seen[0])
            real_wait(seen[0])
