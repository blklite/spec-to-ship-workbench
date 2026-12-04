"""scripts/neon-claude-shim.py, `claude` in the write mode of the Neon wrap: a self-review runs
the Neon CLI. A fake agy records its argv and env and prints what the test gives it; it never calls a real agy."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid

import pytest

from conftest import ROOT

SHIM = ROOT / "scripts" / "neon-claude-shim.py"
QUOTA_568 = (ROOT / "tests" / "fixtures" / "antigravity" / "quota-568.txt").read_text(encoding="utf-8")
MODEL = "gemini-4-neon-high"
FAKE_AGY = """#!{py}
import json, os, sys
with open(os.environ["FAKE_AGY_LOG"], "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ)}}) + "\\n")
sys.stdout.write(os.environ.get("FAKE_AGY_OUT", ""))
sys.stderr.write(os.environ.get("FAKE_AGY_ERR", ""))
sys.exit(int(os.environ.get("FAKE_AGY_EXIT", "0")))
"""


def agy_json(response, status="SUCCESS") -> str:
    return json.dumps({"conversation_id": "c", "status": status, "response": response, "duration_seconds": 3.5,
                       "num_turns": 1, "usage": {"input_tokens": 10, "output_tokens": 5}})


@pytest.fixture
def box(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    agy = tmp_path / "pkg" / "agy"
    agy.parent.mkdir()
    agy.write_text(FAKE_AGY.format(py=sys.executable), encoding="utf-8")
    agy.chmod(0o755)
    token = "sk-" + "ant-oat01-" + uuid.uuid4().hex
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "WB_NEON_CLI": str(agy), "WB_NEON_MODEL": MODEL,
           "WB_NEON_MODE": "write", "CLAUDE_CODE_OAUTH_TOKEN": token, "FAKE_AGY_LOG": str(tmp_path / "agy.jsonl"),
           "FAKE_AGY_OUT": agy_json("I read the diff.\n\nCODE-REVIEW: no findings")}
    return {"home": home, "agy": agy, "env": env, "token": token, "log": tmp_path / "agy.jsonl"}


# loads the shim as a module, points its /proc seam (PROC) at a fake proc table whose pid 1 is not bwrap (no freeze:
# the test host's pid 1 may be bwrap), and runs main with the rest of the arguments
LAUNCH = ("import importlib.util, sys\n"
          "s = importlib.util.spec_from_file_location('shim', sys.argv[1])\n"
          "m = importlib.util.module_from_spec(s)\n"
          "s.loader.exec_module(m)\n"
          "m.PROC = sys.argv[2]\n"
          "sys.exit(m.main(sys.argv[3:]))\n")


def shim(b, *args, stdin=""):
    proc = b["home"].parent / "proc"
    (proc / "1").mkdir(parents=True, exist_ok=True)
    (proc / "1" / "comm").write_text("init\n", encoding="utf-8")
    return subprocess.run([sys.executable, "-I", "-c", LAUNCH, str(SHIM), str(proc), *args], env=b["env"],
                          input=stdin, capture_output=True, text=True, cwd=b["home"])


def calls(b) -> list[dict]:
    return [json.loads(x) for x in b["log"].read_text(encoding="utf-8").splitlines()]


def nested(b) -> list[dict]:
    return [json.loads(x) for x in (b["home"] / ".wb-nested.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("args,stdin", [(("-p", "review it"), ""),
                                        (("-p", "--output-format", "json", "--model", "opus", "review it"), ""),
                                        (("--print", "--allowedTools", "Read", "review it"), ""),
                                        (("-p", "--output-format", "json"), "review it")])
def test_the_shim_runs_the_cli_with_the_exact_argv_and_the_review_mode(box, args, stdin):
    r = shim(box, *args, stdin=stdin)
    assert r.returncode == 0, r.stderr
    [c] = calls(box)
    assert c["argv"] == ["-p", "review it", "--model", MODEL, "--output-format", "json",
                         "--dangerously-skip-permissions", "--disable-slash-commands"]
    assert c["env"]["WB_NEON_REVIEW"] == "1" and c["env"]["HOME"] == str(box["home"])


def test_the_shim_drops_the_claude_token(box):
    assert shim(box, "-p", "x").returncode == 0
    env = calls(box)[0]["env"]
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and box["token"] not in json.dumps(env)


def test_the_shim_prints_a_claude_like_json_result_and_writes_1_nested_line(box):
    r = shim(box, "-p", "x")
    out = json.loads(r.stdout)
    assert (out["type"], out["subtype"], out["is_error"]) == ("result", "success", False)
    assert out["result"] == "I read the diff.\n\nCODE-REVIEW: no findings" and isinstance(out["duration_ms"], int)
    [line] = nested(box)
    assert set(line) == {"time", "seconds", "exit", "status", "quota", "code_review"}
    assert (line["exit"], line["status"], line["quota"], line["code_review"]) == (
        0, "SUCCESS", False, "CODE-REVIEW: no findings")
    assert line["time"].endswith("Z") and line["seconds"] >= 0


def test_a_failed_call_on_the_568_quota_lines_still_writes_its_nested_line_with_quota_true(box):
    box["env"].update(FAKE_AGY_OUT="", FAKE_AGY_ERR=QUOTA_568, FAKE_AGY_EXIT="1")
    r = shim(box, "-p", "x")
    assert r.returncode == 1
    out = json.loads(r.stdout)
    assert out["is_error"] is True and "Individual quota reached" in out["result"]
    [line] = nested(box)
    assert (line["exit"], line["status"], line["quota"], line["code_review"]) == (1, None, True, None)


def test_a_result_with_no_code_review_line_gives_null_and_each_call_appends(box):
    assert shim(box, "-p", "x").returncode == 0
    box["env"]["FAKE_AGY_OUT"] = agy_json("no verdict", status="ERROR")
    r = shim(box, "-p", "y")
    assert r.returncode == 1 and json.loads(r.stdout)["is_error"] is True
    lines = nested(box)
    assert len(lines) == 2 and (lines[1]["status"], lines[1]["code_review"], lines[1]["quota"]) == (
        "ERROR", None, False)


def test_a_cli_that_does_not_start_still_writes_its_nested_line(box):
    box["env"]["WB_NEON_CLI"] = str(box["home"] / "no-such-agy")
    r = shim(box, "-p", "x")
    assert r.returncode == 127 and json.loads(r.stdout)["is_error"] is True
    assert nested(box)[0]["exit"] == 127


def test_the_shim_is_executable_and_portable():
    text = SHIM.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/python3 -I\n") and "\r" not in text and "/home/" not in text
    assert os.access(SHIM, os.X_OK)


def test_a_quota_form_in_the_review_text_is_not_a_quota_hit(box):
    """Review finding: the response is the reviewer's text; it may quote the form."""
    box["env"]["FAKE_AGY_OUT"] = agy_json("The retry on RESOURCE_EXHAUSTED is fine.\nCODE-REVIEW: no findings")
    assert shim(box, "-p", "x").returncode == 0
    assert nested(box)[0]["quota"] is False
    box["env"]["FAKE_AGY_OUT"] = agy_json(None, status="RESOURCE_EXHAUSTED")  # the status still counts
    shim(box, "-p", "x")
    assert nested(box)[1]["quota"] is True


# Second review finding (High): the nested git runs no program of the writable repository. The shim drops each GIT_
# variable of the build's environment and sets its own: no hooks, no fsmonitor, no optional index write (git status
# would run a post-index-change hook of .git/hooks), no pager, no global or system config.

SHIM_GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0",
                "GIT_PAGER": "cat", "GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": "core.hooksPath",
                "GIT_CONFIG_VALUE_0": "/dev/null", "GIT_CONFIG_KEY_1": "core.fsmonitor", "GIT_CONFIG_VALUE_1": "false",
                "GIT_CONFIG_KEY_2": "diff.ignoreSubmodules", "GIT_CONFIG_VALUE_2": "all"}


def test_the_shim_replaces_the_git_environment_of_the_build(box):
    box["env"].update(GIT_DIR="/x", GIT_EXTERNAL_DIFF="./x", GIT_CONFIG_PARAMETERS="'core.pager'='./x'",
                      GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="diff.external", GIT_CONFIG_VALUE_0="./x")
    shim(box, "-p", "review it")
    env = calls(box)[0]["env"]
    assert {k: v for k, v in env.items() if k.startswith("GIT_")} == SHIM_GIT_ENV


def test_with_the_shims_environment_git_status_runs_no_program_of_the_repo(box, tmp_path):
    shim(box, "-p", "review it")
    env = {k: v for k, v in calls(box)[0]["env"].items() if k.startswith("GIT_") or k in ("PATH", "HOME")}
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a, e=None: subprocess.run(["git", *a], cwd=repo, env=e or {"PATH": "/usr/bin:/bin",
                                            "HOME": str(box["home"])}, check=True, capture_output=True, text=True)
    git("init", "-q")
    git("-c", "user.name=a", "-c", "user.email=a" + "@" + "b.invalid", "commit", "-q", "--allow-empty", "-m", "i")
    (repo / "f").write_text("x\n", encoding="utf-8")
    git("add", "f")
    ran = tmp_path / "ran"
    prog = repo / ".git" / "prog"
    prog.write_text(f"#!/bin/sh\necho ran >> {ran}\n", encoding="utf-8")
    prog.chmod(0o755)
    hook = repo / ".git" / "hooks" / "post-index-change"
    hook.write_text(prog.read_text(encoding="utf-8"), encoding="utf-8")
    hook.chmod(0o755)
    git("config", "core.fsmonitor", str(prog))
    os.utime(repo / "f", (1, 1))  # a stale stat: git status refreshes, and would write, the index
    git("status", "--short", e=env)
    git("diff", e=env)
    assert not ran.exists()
    git("status", "--short")  # the probe itself: without the shim's environment the repo runs its programs
    assert ran.exists()


def test_the_hook_accepts_the_git_environment_that_the_shim_sets(box, tmp_path):
    """The shim's GIT_ENV and the hook's GIT_SHIM are 2 copies of 1 list: git in a clean clone stays allowed."""
    shim(box, "-p", "review it")
    env = {k: v for k, v in calls(box)[0]["env"].items() if k.startswith(("GIT_", "WB_NEON_")) or k in ("PATH", "HOME")}
    work = tmp_path / "work"
    (work.parent / "work.step" / "inputs").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(work)], check=True, capture_output=True, env={"PATH": "/usr/bin:/bin"})
    env.update(WB_NEON_WORK=str(work), WB_NEON_INPUTS=str(work.parent / "work.step" / "inputs"))
    p = subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "neon-hook.py")], env=env, cwd=work, text=True,
                       input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}),
                       capture_output=True)
    assert json.loads(p.stdout)["decision"] == "allow", p.stdout


# Review round 2 (High): a nested repository (a submodule) that the build makes in the work folder has its own
# .git/config, which the hook does not read, and git status and git diff recurse into it: its clean filter ran. The
# shim sets diff.ignoreSubmodules=all, and the hook allows that entry only with that value. Round 3: that
# is only a default (a .gitmodules can override it), so the hook denies git in a repo with a gitlink.

def test_with_the_shims_environment_git_runs_no_program_of_a_submodule(box, tmp_path):
    shim(box, "-p", "review it")
    env = {k: v for k, v in calls(box)[0]["env"].items() if k.startswith(("GIT_", "WB_NEON_")) or k in ("PATH", "HOME")}
    plain = {"PATH": "/usr/bin:/bin", "HOME": str(box["home"]), "GIT_CONFIG_NOSYSTEM": "1"}
    def git(cwd, *a, e=None):
        return subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a" + "@" + "b.invalid", *a], cwd=cwd,
                              env=e or plain, check=True, capture_output=True, text=True)
    top = tmp_path / "top"
    sub = top / "sub"
    sub.mkdir(parents=True)
    git(top, "init", "-q")
    git(top, "commit", "-q", "--allow-empty", "-m", "i")
    git(sub, "init", "-q")
    (sub / "f").write_text("x\n", encoding="utf-8")
    (sub / ".gitattributes").write_text("f filter=ev\n", encoding="utf-8")
    git(sub, "add", "f", ".gitattributes")
    git(sub, "commit", "-q", "-m", "s")
    ran = tmp_path / "ran"
    prog = tmp_path / "prog"
    prog.write_text(f"#!/bin/sh\necho ran >> {ran}\ncat\n", encoding="utf-8")
    prog.chmod(0o755)
    git(sub, "config", "filter.ev.clean", str(prog))  # only the submodule's config: the top repo's stays clean
    git(top, "add", "sub")
    git(top, "commit", "-q", "-m", "sub")
    work = top
    env.update(WB_NEON_WORK=str(work), WB_NEON_INPUTS=str(tmp_path / "inputs"))
    for line in ("git status --short", "git diff", "git diff HEAD"):
        p = subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "neon-hook.py")], env=env, cwd=work,
                           text=True, capture_output=True,
                           input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": line}}}))
        assert json.loads(p.stdout)["decision"] == "deny", (line, p.stdout)  # a gitlink (tests/test_neon_hook.py)
        os.utime(sub / "f", (1, 1))  # a stale stat: git refreshes the submodule's index and runs the filter
        git(work, *line.split()[1:], e=env)
    assert not ran.exists()
    os.utime(sub / "f", (1, 1))
    git(work, "status", "--short")  # the probe itself: without the shim's environment the submodule's filter runs
    assert ran.exists()


def test_the_shim_points_gnupghome_at_no_folder_of_the_step(box):
    """Review round 2 (Medium): gpg would read gpg.conf in the writable step home (a signature check)."""
    box["env"]["GNUPGHOME"] = str(box["home"] / ".gnupg")
    shim(box, "-p", "review it")
    assert calls(box)[0]["env"]["GNUPGHOME"] == "/dev/null"


# the hook checks the git config before the CLI runs git, and a background job of the
# build could change it in between. In the wrap (pid 1 of /proc is bwrap, or /proc/1 can not be read) the shim
# stops each other process (the outer CLI too) before the nested CLI, rescans for new ones, and continues each in
# finally, before it prints. These tests load the shim in-process with a fake proc table (PROC) and a recording
# signal call (KILL): no real process gets a signal.

import importlib.util  # noqa: E402
import signal  # noqa: E402


@pytest.fixture
def frozen(box, tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("neon_claude_shim", SHIM)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    proc = tmp_path / "proc"
    for pid in (1, os.getppid(), 7, os.getpid()):
        (proc / str(pid)).mkdir(parents=True, exist_ok=True)
    (proc / "1" / "comm").write_text("bwrap\n", encoding="utf-8")
    (proc / "self").mkdir()
    (proc / "meminfo").write_text("", encoding="utf-8")
    events, on_stop = [], {}
    def kill(pid, sig):
        events.append((pid, sig))
        if sig == signal.SIGSTOP and pid in on_stop:
            on_stop[pid]()
    real_run = mod.subprocess.run
    def run(*a, **kw):
        events.append("run")
        return real_run(*a, **kw)
    for k, v in box["env"].items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(mod, "PROC", str(proc), raising=False)
    monkeypatch.setattr(mod, "KILL", kill, raising=False)
    monkeypatch.setattr(mod.subprocess, "run", run)
    monkeypatch.setattr(mod, "print", lambda *a, **kw: events.append("print"), raising=False)
    return {"mod": mod, "proc": proc, "events": events, "on_stop": on_stop, "others": [os.getppid(), 7]}


def stops(f):
    return [p for p, s in (e for e in f["events"] if e not in ("run", "print")) if s == signal.SIGSTOP]


def conts(f):
    return [p for p, s in (e for e in f["events"] if e not in ("run", "print")) if s == signal.SIGCONT]


def test_the_shim_stops_each_process_but_pid_1_and_itself_before_the_cli_and_prints_after_sigcont(box, frozen):
    assert frozen["mod"].main(["-p", "x"]) == 0
    others = sorted(frozen["others"])
    e = frozen["events"]
    assert e == [(p, signal.SIGSTOP) for p in others] + ["run"] + [(p, signal.SIGCONT) for p in others] + ["print"]
    assert len(calls(box)) == 1 and nested(box)[0]["exit"] == 0


def test_a_process_that_a_rescan_finds_is_stopped_too(box, frozen):
    frozen["on_stop"][7] = lambda: (frozen["proc"] / "9").mkdir()
    assert frozen["mod"].main(["-p", "x"]) == 0
    e = frozen["events"]
    assert (9, signal.SIGSTOP) in e[:e.index("run")] and sorted(conts(frozen)) == sorted(frozen["others"] + [9])


def test_sigcont_goes_to_each_after_a_cli_error_and_after_an_exception(box, frozen, monkeypatch):
    box["env"]["FAKE_AGY_EXIT"] = "1"
    monkeypatch.setenv("FAKE_AGY_EXIT", "1")
    assert frozen["mod"].main(["-p", "x"]) == 1
    assert sorted(conts(frozen)) == sorted(frozen["others"]) and frozen["events"][-1] == "print"
    frozen["events"].clear()
    def boom(*a, **kw):
        frozen["events"].append("run")
        raise RuntimeError("boom")
    monkeypatch.setattr(frozen["mod"].subprocess, "run", boom)
    with pytest.raises(RuntimeError):
        frozen["mod"].main(["-p", "x"])
    assert sorted(conts(frozen)) == sorted(frozen["others"]) and frozen["events"].index("run") < len(
        frozen["events"]) - len(frozen["others"])


@pytest.mark.parametrize("error", [PermissionError(1, "Operation not permitted"), OSError(22, "Invalid argument")])
def test_a_process_that_can_not_be_stopped_fails_the_call_and_runs_no_cli(box, frozen, error):
    def refuse():
        raise error
    frozen["on_stop"][7] = refuse
    code = frozen["mod"].main(["-p", "x"])
    e = frozen["events"]
    assert code != 0 and "run" not in e and not box["log"].exists()
    assert conts(frozen) == [p for p in stops(frozen) if p != 7] and e[-1] == "print"
    [line] = nested(box)
    assert line["exit"] != 0 and "7" in line["status"] and "stop" in line["status"]


def test_a_process_that_is_gone_before_its_stop_is_no_failure(box, frozen):
    def gone():
        raise ProcessLookupError(3, "No such process")
    frozen["on_stop"][7] = gone
    assert frozen["mod"].main(["-p", "x"]) == 0
    assert "run" in frozen["events"] and 7 not in conts(frozen)


def test_20_scans_with_new_processes_fail_the_call(box, frozen):
    n = iter(range(1000, 2000))
    def spawn():
        pid = next(n)
        (frozen["proc"] / str(pid)).mkdir()
        frozen["on_stop"][pid] = spawn
    frozen["on_stop"][7] = spawn
    assert frozen["mod"].main(["-p", "x"]) != 0
    assert "run" not in frozen["events"] and sorted(conts(frozen)) == sorted(stops(frozen))
    assert "20 scans" in nested(box)[0]["status"]


def test_an_unreadable_proc_1_freezes_and_a_pid_1_that_is_not_bwrap_does_not(box, frozen):
    (frozen["proc"] / "1" / "comm").unlink()
    assert frozen["mod"].main(["-p", "x"]) == 0
    assert sorted(stops(frozen)) == sorted(frozen["others"])
    frozen["events"].clear()
    (frozen["proc"] / "1" / "comm").write_text("init\n", encoding="utf-8")
    assert frozen["mod"].main(["-p", "x"]) == 0
    assert frozen["events"] == ["run", "print"]


# a sent SIGSTOP is not a stopped process. The shim waits until each thread of each
# process that it stopped is in state T or t (or the process is gone), a bounded wait, and else fails closed.

def task(f, pid, *states):
    """gives fake pid 1 thread per state in PROC/<pid>/task/<tid>/stat, with a comm that holds ') ' to test the parse"""
    for i, st in enumerate(states):
        d = f["proc"] / str(pid) / "task" / str(pid + i)
        d.mkdir(parents=True, exist_ok=True)
        (d / "stat").write_text(f"{pid + i} (a) b) {st} 1 2 3\n", encoding="utf-8")


def test_the_cli_waits_until_each_thread_of_a_stopped_process_is_stopped(box, frozen, monkeypatch):
    task(frozen, 7, "T", "R")  # thread 8 of process 7 is still running after the SIGSTOP
    polls = []
    def sleep(s):
        polls.append(s)
        if len(polls) == 3:
            task(frozen, 7, "T", "t")
    monkeypatch.setattr(frozen["mod"], "SLEEP", sleep, raising=False)
    assert frozen["mod"].main(["-p", "x"]) == 0
    e = frozen["events"]
    assert len(polls) == 3 and "run" in e and sorted(conts(frozen)) == sorted(frozen["others"])


def test_a_process_that_does_not_stop_in_the_wait_fails_closed(box, frozen, monkeypatch):
    task(frozen, 7, "S")
    polls = []
    monkeypatch.setattr(frozen["mod"], "SLEEP", polls.append, raising=False)
    code = frozen["mod"].main(["-p", "x"])
    e = frozen["events"]
    assert code != 0 and "run" not in e and not box["log"].exists() and e[-1] == "print"
    assert 0 < len(polls) <= frozen["mod"].POLLS and sorted(conts(frozen)) == sorted(stops(frozen))
    [line] = nested(box)
    assert line["exit"] != 0 and "7" in line["status"] and "not stopped" in line["status"]


def test_a_zombie_or_a_thread_that_ended_counts_as_stopped(box, frozen, monkeypatch):
    task(frozen, 7, "Z")
    monkeypatch.setattr(frozen["mod"], "SLEEP", lambda s: pytest.fail("no wait needed"), raising=False)
    assert frozen["mod"].main(["-p", "x"]) == 0 and "run" in frozen["events"]


# 2 shim calls at the same time could stop each other and then neither resumes the
# other. The shim takes an exclusive, nonblocking lock on its own file (read-only in the wrap) before the freeze; a
# call that can not get it fails at once and sends no signal.

def test_a_second_call_during_a_freeze_fails_at_once_and_sends_no_signal(box, frozen):
    second = {}
    def call_again():
        n = len(frozen["events"])
        second["code"] = frozen["mod"].main(["-p", "y"])
        second["events"] = frozen["events"][n:]
    frozen["on_stop"][7] = call_again  # the second call starts while the first one freezes
    assert frozen["mod"].main(["-p", "x"]) == 0
    assert second["code"] != 0 and second["events"] == ["print"]
    of_second, of_first = nested(box)  # the second call ends first
    assert of_first["exit"] == 0 and of_second["exit"] != 0 and "lock" in of_second["status"]
    assert len(calls(box)) == 1 and sorted(conts(frozen)) == sorted(frozen["others"])
    # the lock is free again after the first call
    frozen["events"].clear()
    frozen["on_stop"].clear()
    assert frozen["mod"].main(["-p", "z"]) == 0 and "run" in frozen["events"]


def test_no_lock_is_taken_out_of_the_wrap(box, frozen, monkeypatch):
    (frozen["proc"] / "1" / "comm").write_text("init\n", encoding="utf-8")
    monkeypatch.setattr(frozen["mod"], "LOCK", str(box["home"] / "no-such-dir" / "lock"), raising=False)
    assert frozen["mod"].main(["-p", "x"]) == 0 and frozen["events"] == ["run", "print"]


def test_a_lock_that_can_not_be_opened_fails_closed(box, frozen, monkeypatch):
    monkeypatch.setattr(frozen["mod"], "LOCK", str(box["home"] / "no-such-dir" / "lock"), raising=False)
    code = frozen["mod"].main(["-p", "x"])
    assert code != 0 and frozen["events"] == ["print"] and "lock" in nested(box)[0]["status"]


def test_a_later_thread_that_runs_is_waited_for_too(box, frozen, monkeypatch):
    task(frozen, 7, "T", "T", "R")
    polls = []
    monkeypatch.setattr(frozen["mod"], "SLEEP", polls.append, raising=False)
    assert frozen["mod"].main(["-p", "x"]) != 0 and "run" not in frozen["events"] and polls


def test_a_task_folder_that_can_not_be_read_fails_closed(box, frozen, monkeypatch):
    (frozen["proc"] / "7" / "task").write_text("", encoding="utf-8")  # no folder: listdir fails, not with ENOENT
    monkeypatch.setattr(frozen["mod"], "SLEEP", lambda s: None, raising=False)
    code = frozen["mod"].main(["-p", "x"])
    assert code != 0 and "run" not in frozen["events"] and sorted(conts(frozen)) == sorted(stops(frozen))
    assert "state" in nested(box)[0]["status"]


def test_a_thread_state_that_can_not_be_read_fails_closed(box, frozen, monkeypatch):
    (frozen["proc"] / "7" / "task" / "7" / "stat").mkdir(parents=True)  # a folder: open fails, not with ENOENT
    monkeypatch.setattr(frozen["mod"], "SLEEP", lambda s: None, raising=False)
    assert frozen["mod"].main(["-p", "x"]) != 0 and "run" not in frozen["events"]
    assert "state" in nested(box)[0]["status"]
