"""scripts/wb-test.py, the test wrapper of a builder or rework step,
and its setup in wb/machine.py. The fixture test folders are written to tmp_path
at run time, so that the main suite never collects them."""

from __future__ import annotations

import importlib.util
import os
import re
import shlex
import signal
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from conftest import ROOT
from wb import machine, state, tracker
from wb_fakes import start

WRAPPER = ROOT / "scripts" / "wb-test.py"
PASS = "def test_ok():\n    pass\n"
FAIL = "def test_bad():\n    assert 1 == 2, 'one is not two'\n"
MARKER = "import pathlib\n\ndef test_marks():\n    pathlib.Path('ran').write_text('x')\n"


def run(tmp_path, files: dict, *args, wrapper_args=None):
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    for name, text in files.items():
        (proj / name).write_text(text, encoding="utf-8")
    argv = wrapper_args if wrapper_args is not None else ["--log-dir", str(tmp_path / "logs"), "-p", "no:cacheprovider"]
    return subprocess.run([sys.executable, str(WRAPPER), *argv, *args], cwd=proj,
                          capture_output=True, text=True)


def the_log(tmp_path) -> Path:
    (log,) = (tmp_path / "logs").glob("*.log")
    return log


def raw(tmp_path) -> str:
    return the_log(tmp_path).read_text(encoding="utf-8")


# --- AC 1: the summary ---

def test_summary_lists_each_failure(tmp_path):
    deep = ("def deep(n):\n    if n == 0:\n        assert False\n    deep(n - 1)\n\n"
            "def test_deep():\n    deep(20)\n")
    skip = "import pytest\n\n" "@pytest.mark.skip\ndef test_skip():\n    pass\n"
    r = run(tmp_path, {"test_a.py": PASS + FAIL + skip + deep})
    assert r.returncode == 1
    log = the_log(tmp_path)
    cases = ET.parse(log.with_suffix(".xml")).getroot().iter("testcase")
    texts = {c.get("name"): c.find("failure").text.splitlines() for c in cases if c.find("failure") is not None}
    assert len(texts["test_bad"]) <= 15 < len(texts["test_deep"])
    assert r.stdout.splitlines() == [
        "WB-TEST: passed 1, failed 2, errors 0, skipped 1",
        "FAILED test_a::test_bad", "  AssertionError: one is not two", *("  " + x for x in texts["test_bad"]), "",
        "FAILED test_a::test_deep", "  assert False", *("  " + x for x in texts["test_deep"][-15:]),
        f"  ... {len(texts['test_deep']) - 15} more lines in the log", "",
        f"WB-TEST LOG: {log}"]


def test_a_teardown_error_is_a_block_of_its_own(tmp_path):
    fixture = ("import pytest\n\n" "@pytest.fixture\ndef f():\n    yield\n    raise RuntimeError('in teardown')\n\n"
               "def test_t(f):\n    assert 0\n")
    out = run(tmp_path, {"test_t.py": fixture}).stdout.splitlines()
    assert out[0] == "WB-TEST: passed 0, failed 1, errors 1, skipped 0"
    assert [x for x in out if x.startswith(("FAILED", "ERROR"))] == ["FAILED test_t::test_t", "ERROR test_t::test_t"]


def test_a_unique_stem_in_the_folder(tmp_path, monkeypatch):
    """In 1 second: the next n; a stem whose .xml is left from an earlier run is not taken either."""
    import datetime as dt
    spec = importlib.util.spec_from_file_location("wb_test", WRAPPER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fixed = type("dt", (), {"timezone": dt.timezone, "datetime": type("d", (), {
        "now": staticmethod(lambda tz: dt.datetime(2026, 12, 1, tzinfo=tz))})})
    monkeypatch.setattr(mod, "dt", fixed)
    (tmp_path / "test-20261201T000000-1.xml").write_text("<testsuites/>", encoding="utf-8")
    (a, fa), (b, fb) = mod.new_log(tmp_path), mod.new_log(tmp_path)
    os.close(fa), os.close(fb)
    assert (a, b) == ("test-20261201T000000-2", "test-20261201T000000-3")


# --- AC 2: the raw fallback ---

def test_unknown_option_prints_the_raw_output(tmp_path):
    r = run(tmp_path, {"test_a.py": PASS}, "--nosuch")
    log = the_log(tmp_path)
    assert r.returncode == 4 and not log.with_suffix(".xml").exists()
    assert r.stdout == raw(tmp_path) + (
        f"WB-TEST: the output could not be parsed; the raw output is above\nWB-TEST LOG: {log}\n")
    assert "--nosuch" in r.stdout


@pytest.mark.parametrize("xml", ["<testsuites><testsuite", '<testsuites><testsuite name="x"/></testsuites>',
                                 "<testsuites/>", '<?xml version="1.0" encoding="nosuch"?><testsuites/>'])
def test_a_broken_xml_prints_the_raw_output(tmp_path, xml):
    """A conftest overwrites the XML after pytest wrote it: broken, no counts, no testsuite, unknown encoding."""
    conftest = f"def pytest_unconfigure(config):\n    open(config.option.xmlpath, 'w').write({xml!r})\n"
    r = run(tmp_path, {"conftest.py": conftest, "test_a.py": PASS})
    assert r.returncode == 0
    log = the_log(tmp_path)
    assert r.stdout == raw(tmp_path) + (
        f"WB-TEST: the output could not be parsed; the raw output is above\nWB-TEST LOG: {log}\n")
    assert "1 passed" in r.stdout


# --- AC 3 and 4: the exit code, the collection error ---

@pytest.mark.parametrize("text, args, code", [(PASS, (), 0), (FAIL, (), 1), ("import nosuchmod\n", (), 2),
                                              (PASS, ("--nosuch",), 4), ("x = 1\n", (), 5)])
def test_exit_code_is_pytest_s(tmp_path, text, args, code):
    assert run(tmp_path, {"test_a.py": text}, *args).returncode == code


@pytest.mark.skipif(os.name != "posix", reason="a signal death is POSIX")
@pytest.mark.parametrize("sig", ["SIGTERM", "SIGINT", "SIGKILL"])  # SIGINT: Python has a handler of its own for it
def test_a_pytest_killed_by_a_signal_kills_the_wrapper_with_it(tmp_path, sig):
    # SIGKILL: no handler can be set for it, in the test or in the wrapper
    kill = ("" if sig == "SIGKILL" else f"signal.signal(signal.{sig}, signal.SIG_DFL)\n    ") + \
        f"os.kill(os.getpid(), signal.{sig})"
    r = run(tmp_path, {"test_k.py": f"import os, signal\n\ndef test_k():\n    {kill}\n"})
    assert r.returncode == -getattr(signal, sig) and r.stderr == ""
    assert r.stdout.endswith(f"WB-TEST LOG: {the_log(tmp_path)}\n")


@pytest.mark.parametrize("argv", [[], ["--log-dir"], ["--log-dir", ""], ["-x", "--log-dir", "d"]])
def test_no_log_dir_is_a_usage_error(tmp_path, argv):
    r = run(tmp_path, {"test_m.py": MARKER}, wrapper_args=argv)
    assert r.returncode == 2 and r.stdout == ""
    assert r.stderr.startswith("usage: python3 wb-test.py --log-dir <dir>") and len(r.stderr.splitlines()) == 1
    assert not (tmp_path / "proj" / "ran").exists()


def test_log_dir_that_cannot_be_made(tmp_path):
    (tmp_path / "file").write_text("x", encoding="utf-8")
    r = run(tmp_path, {"test_m.py": MARKER}, wrapper_args=["--log-dir", str(tmp_path / "file" / "logs")])
    assert r.returncode == 2 and r.stdout == "" and len(r.stderr.splitlines()) == 1
    assert not (tmp_path / "proj" / "ran").exists()


def test_a_module_that_does_not_import(tmp_path):
    r = run(tmp_path, {"test_bad.py": "import nosuchmod\n"})
    out = r.stdout.splitlines()
    assert r.returncode == 2
    assert out[0] == "WB-TEST: passed 0, failed 0, errors 1, skipped 0"
    assert out[1].startswith("ERROR ") and out[1].endswith("test_bad") and out[2] == "  collection failure"
    assert "ModuleNotFoundError" in r.stdout


# --- AC 5: the log is whole ---

def test_the_log_holds_a_long_output(tmp_path):
    """Equal to a direct pytest run with its own --junitxml, after masking the duration and the xml path line."""
    long = "def test_long():\n    for i in range(5000):\n        print(f'line {i}')\n"
    r = run(tmp_path, {"test_l.py": long}, "-s")
    assert r.returncode == 0
    log = the_log(tmp_path).read_bytes()
    assert all(f"line {i}\n".encode() in log for i in range(5000))
    direct = subprocess.run([sys.executable, "-m", "pytest", f"--junitxml={tmp_path / 'other.xml'}", "-p",
                             "no:cacheprovider", "-s"], cwd=tmp_path / "proj", capture_output=True).stdout

    def mask(b):
        b = re.sub(rb"in [0-9.]+s", b"in Ts", b)
        return re.sub(rb"generated xml file: [^\n]*", b"generated xml file: X", b)
    assert mask(log) == mask(direct)


# --- AC 6: the step setup ---

def item(tmp_path) -> dict:
    st = state.new("7")
    spec = tmp_path / "spec.md"
    spec.write_text("spec", encoding="utf-8")
    st["spec"] = {"path": str(spec), "sha256": "0" * 64}
    st["work"] = {"folder": str(tmp_path / "work" / "7"), "branch": "feature/7", "base": "main"}
    return st


def wrapper_lines(prompt: Path) -> list[str]:
    head = prompt.read_text(encoding="utf-8").split("\n\n<!--")[0]
    return [x for x in head.splitlines() if x.startswith("- Test wrapper:")]


@pytest.mark.skipif(os.name != "posix", reason="a symlink needs a privilege on Windows")
@pytest.mark.parametrize("role", ["builder", "rework"])
def test_a_wrapped_step_gets_the_wrapper_copy_and_the_line(tmp_path, role):
    st = item(tmp_path)
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    st["work"]["folder"] = str(tmp_path / "link" / "7")  # the wrapper binds the `pwd -P` path
    inputs = machine.step_dir(st) / "inputs"  # reached through the symlink, as run_one makes it
    inputs.mkdir(parents=True)
    lines = machine.write_prompt(st, role, tmp_path, inputs, notes=True).read_text(encoding="utf-8").splitlines()
    assert (inputs / "wb-test.py").read_bytes() == WRAPPER.read_bytes()
    step = tmp_path / "real" / "7.step"
    line = f"- Test wrapper: python3 {step / 'inputs' / 'wb-test.py'} --log-dir {step / 'home' / 'test-logs'} [pytest args]"
    assert lines[lines.index(line) + 1:lines.index(line) + 4] == list(machine.STEP_NOTES)


@pytest.mark.parametrize("role", sorted(machine.PROMPTS))
def test_the_line_of_a_step_with_no_wrap(tmp_path, role):
    st = item(tmp_path)
    got = wrapper_lines(machine.write_prompt(st, role, tmp_path))
    if role in ("builder", "rework"):
        assert got == [f"- Test wrapper: python3 {ROOT / 'scripts' / 'wb-test.py'} --log-dir"
                       f" {tmp_path / 'test-logs'} [pytest args]"]
    else:
        assert got == []


def test_other_wrapped_roles_get_no_line_and_no_copy(tmp_path):
    st = item(tmp_path)
    for role in ("spec-checker", "reviewer", "second-reviewer"):
        inputs = tmp_path / role
        inputs.mkdir()
        assert wrapper_lines(machine.write_prompt(st, role, tmp_path, inputs)) == []
        assert not (inputs / "wb-test.py").exists()


@pytest.mark.parametrize("role", ["builder", "rework"])
@pytest.mark.parametrize("outcome", ["OK", "FAILED", "TIMEOUT"])
def test_the_logs_of_a_wrapped_step_stay_in_the_step_home(tmp_path, monkeypatch, outcome, role):
    """wb copies nothing from the step home into the run folder: the logs stay where the step wrote them."""
    import runner_fakes
    cfg, _, _ = start(tmp_path, monkeypatch)
    cfg["runners"]["fake-builder"]["wrap"] = [runner_fakes.install_wrap(monkeypatch, tmp_path)]
    st = state.load(cfg, "7")
    st["stage"] = "build" if role == "builder" else "review"
    log = "test-20261201T000000-1.log"

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        (machine.step_dir(st) / "home" / "test-logs").mkdir()
        (machine.step_dir(st) / "home" / "test-logs" / log).write_bytes(b"the log\n")
        return {"status": outcome, "last_line": None, "reason": "r", "usd": 0, "seconds": 1.0}

    monkeypatch.setattr(machine, "run_step", step)
    s = machine.run_one(cfg, tracker.make(cfg), st, role, "fake-builder")
    assert not (Path(s["run_folder"]) / "test-logs").exists()
    assert (machine.step_dir(st) / "home" / "test-logs" / log).read_bytes() == b"the log\n"


TOKEN = ("fake" + "-tok-" + "Zq9" * 12).encode()  # built from pieces: no file holds a token
REVIEW = TOKEN.replace(b"tok", b"rev")


def test_the_pytest_of_the_wrapper_gets_no_credential_of_the_runner(tmp_path, monkeypatch):
    from runner.adapters import claude
    assert all(f'"{k}"' in WRAPPER.read_text(encoding="utf-8") for k in claude.SECRET_ENV)
    for k in claude.SECRET_ENV:
        monkeypatch.setenv(k, TOKEN.decode())
    r = run(tmp_path, {"test_e.py": "import os\n\ndef test_env():\n    assert 0, repr(dict(os.environ))\n"})
    assert r.returncode == 1 and "FAILED" in r.stdout and TOKEN.decode() not in r.stdout
    assert [f.name for f in (tmp_path / "logs").iterdir() if TOKEN in f.read_bytes()] == []


@pytest.mark.parametrize("wrapped", [True, False])
def test_the_wrapper_line_quotes_a_path_with_a_space(tmp_path, wrapped):
    st, run_dir = item(tmp_path), tmp_path / "run dir"
    st["work"]["folder"] = str(tmp_path / "a b" / "7")
    step = machine.step_dir(st).resolve()
    for d in (step / "inputs", run_dir):
        d.mkdir(parents=True)
    (line,) = wrapper_lines(machine.write_prompt(st, "builder", run_dir, step / "inputs" if wrapped else None))
    want = ((step / "inputs" / "wb-test.py", step / "home" / "test-logs") if wrapped
            else (WRAPPER, run_dir / "test-logs"))
    assert shlex.split(line[len("- Test wrapper: "):-len(" [pytest args]")]) == \
        ["python3", str(want[0]), "--log-dir", str(want[1])]


# --- AC 7: the prompts and the docs ---

@pytest.mark.parametrize("name", ["build.md", "rework.md"])
def test_the_prompts_name_the_wrapper(name):
    text = " ".join((ROOT / "prompts" / name).read_text(encoding="utf-8").split())
    assert "Run the tests with the test wrapper of the Inputs block." in text
    assert "Read the full log only when the summary does not explain a failure." in text
    assert re.search(r"Never pipe (a test run|the test runner) through `(head` or `tail|tail` or `head)`", text)
    assert "A repository whose tests are not pytest keeps the commands of its brief." in text


def test_the_readme_describes_the_wrapper_and_the_logs():
    text = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    assert "`scripts/wb-test.py`" in text and "`test-logs/` (the logs of the test wrapper" in text
    assert "- Test wrapper: python3 <wrapper> --log-dir <dir> [pytest args]" in text
    assert "its logs stay there, and the next wrapped step clears them: wb copies nothing from the step home" in text
    assert "claude-token" not in text.split("**The test wrapper.**")[1].split("\n")[0]
