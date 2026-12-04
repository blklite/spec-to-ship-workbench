"""1 operation, 5 statuses, driven by the fake adapter.

The fake adapter runs a reply script as a real subprocess, so the exit code,
the time limit and the stdout file take the real path.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from conftest import ROOT
from runner import UsageError
from runner.step import STATUSES, main, run_step

PROMPT = ROOT / "prompts" / "spec-check.md"
GOOD = "Notes.\n\nSPEC-CHECK 7: GO"


@pytest.fixture
def work(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    return tmp_path


def fake_cfg(tmp_path, **reply) -> dict:
    script = tmp_path / "reply.json"
    script.write_text(json.dumps(reply), encoding="utf-8")
    return {"runners": {"fake": {"adapter": "fake", "model": "fake-model", "script": str(script)}}}


def step(tmp_path, cfg, timeout=30.0, prompt=PROMPT, runner="fake"):
    return run_step(tmp_path / "work", prompt, timeout, runner, tmp_path / "run", cfg=cfg)


def test_statuses():
    assert STATUSES == ("OK", "INVALID", "TIMEOUT", "UNAVAILABLE", "FAILED")


def test_ok(work):
    c = step(work, fake_cfg(work, final_text=GOOD))
    assert (c["status"], c["reason"], c["last_line"], c["exit_code"]) == (
        "OK", "SPEC-CHECK 7: GO", "SPEC-CHECK 7: GO", 0)


def test_invalid_last_line(work):
    c = step(work, fake_cfg(work, final_text="SPEC-CHECK 7: GO\nDone."))
    assert c["status"] == "INVALID"
    assert c["reason"] == "the last line is not an allowed line: Done."


@pytest.mark.parametrize("reply", [{"final_text": ""}, {"final_text": None}, {"stdout": "not json"}])
def test_invalid_no_final_text(work, reply):
    c = step(work, fake_cfg(work, **reply))
    assert c["status"] == "INVALID"
    assert c["reason"].startswith("no final text")
    assert c["last_line"] is None


def test_timeout(work):
    c = step(work, fake_cfg(work, final_text=GOOD, delay=30), timeout=1.0)
    assert c["status"] == "TIMEOUT"
    assert c["exit_code"] is None
    assert 1.0 <= c["seconds"] < 20
    assert c["reason"].startswith("stopped at the time limit after ")


def test_unavailable(work):
    cfg = fake_cfg(work, final_text=GOOD)
    cfg["runners"]["fake"]["command"] = "no-such-cli-for-the-workbench"
    c = step(work, cfg)
    assert c["status"] == "UNAVAILABLE"
    assert c["reason"] == f"no-such-cli-for-the-workbench is not on PATH ({os.environ.get('PATH', os.defpath)})"
    assert c["exit_code"] is None
    assert (work / "run" / "counters.json").is_file()


def test_unavailable_names_the_searched_path(work, monkeypatch):
    """the reason keeps its first words and names the PATH it searched."""
    cfg = fake_cfg(work, final_text=GOOD)
    cfg["runners"]["fake"]["command"] = "no-such-cli-for-the-workbench"
    searched = str(work / "empty")
    monkeypatch.setenv("PATH", searched)
    c = step(work, cfg)
    assert c["reason"].startswith("no-such-cli-for-the-workbench is not on PATH")
    assert c["reason"] == f"no-such-cli-for-the-workbench is not on PATH ({searched})"


def test_failed(work):
    c = step(work, fake_cfg(work, final_text="it broke", exit_code=3))
    assert c["status"] == "FAILED"
    assert c["exit_code"] == 3
    assert "exited with code 3" in c["reason"]


def test_failed_with_no_text(work):
    c = step(work, fake_cfg(work, final_text=None, exit_code=1))
    assert (c["status"], c["exit_code"]) == ("FAILED", 1)


def test_nonzero_exit_with_an_allowed_line_is_ok(work):
    """AC 8: FAILED needs a non-zero exit with no allowed last line."""
    c = step(work, fake_cfg(work, final_text=GOOD, exit_code=1))
    assert (c["status"], c["exit_code"]) == ("OK", 1)


def test_the_fake_reads_its_script_from_the_config(work):
    """AC 7: the reply script that config names gives the text and the counters."""
    c = step(work, fake_cfg(work, final_text=GOOD,
                            counters={"input": 11, "output": 7, "cache_read": 3, "cache_write": 2}))
    assert (c["input_tokens"], c["output_tokens"], c["cache_read_tokens"], c["cache_write_tokens"]) == (
        11, 7, 3, 2)


def test_example_fake_runner_replays(work):
    """The fake runner of the example config, with a prompt that wants ECHO: OK."""
    prompt = work / "echo.md"
    prompt.write_text("The last line of your reply is exactly\n\n```\nECHO: OK\n```\n", encoding="utf-8")
    c = run_step(work / "work", prompt, 30, "fake", work / "run", cfg=ROOT / "config" / "workbench.example.toml")
    assert c["status"] == "OK"


def test_a_fenced_allowed_line_is_ok(work):
    """the line inside a final fence is the last line."""
    fence = "`" * 3
    c = step(work, fake_cfg(work, final_text=f"Notes.\n\n{fence}\nSPEC-CHECK 7: GO\n{fence}\n"))
    assert (c["status"], c["reason"], c["last_line"]) == ("OK", "SPEC-CHECK 7: GO", "SPEC-CHECK 7: GO")


def test_a_fenced_wrong_line_is_invalid_and_named(work):
    fence = "`" * 3
    c = step(work, fake_cfg(work, final_text=f"Notes.\n\n{fence}\nSPEC-CHECK 7: go\n{fence}"))
    assert (c["status"], c["last_line"]) == ("INVALID", "SPEC-CHECK 7: go")
    assert c["reason"] == "the last line is not an allowed line: SPEC-CHECK 7: go"

# --- the command line -------------------------------------------------------

def args(work, timeout="30", prompt=PROMPT, runner="fake"):
    return ["--folder", str(work / "work"), "--prompt", str(prompt), "--timeout", timeout,
            "--runner", runner, "--out", str(work / "run")]


@pytest.mark.parametrize("reply,status", [
    ({"final_text": GOOD}, "OK"),
    ({"final_text": "nope"}, "INVALID"),
    ({"final_text": GOOD, "delay": 30}, "TIMEOUT"),
    ({"final_text": "x", "exit_code": 4}, "FAILED"),
])
def test_cli_status_line(work, capsys, reply, status):
    timeout = "1" if reply.get("delay") else "30"
    assert main(args(work, timeout), cfg=fake_cfg(work, **reply)) == 0
    last = capsys.readouterr().out.rstrip("\n").split("\n")[-1]
    assert last.startswith(f"STEP: {status} fake: ")
    if status == "OK":
        assert last == "STEP: OK fake: SPEC-CHECK 7: GO"


def test_cli_unavailable(work, capsys):
    cfg = fake_cfg(work, final_text=GOOD)
    cfg["runners"]["fake"]["command"] = "no-such-cli-for-the-workbench"
    assert main(args(work), cfg=cfg) == 0
    last = capsys.readouterr().out.rstrip("\n").split("\n")[-1]
    assert last == f"STEP: UNAVAILABLE fake: no-such-cli-for-the-workbench is not on PATH ({os.environ.get('PATH', os.defpath)})"


def test_cli_timeout_takes_a_float(work, capsys):
    assert main(args(work, "0.5"), cfg=fake_cfg(work, final_text=GOOD, delay=30)) == 0
    assert capsys.readouterr().out.rstrip("\n").split("\n")[-1].startswith("STEP: TIMEOUT fake: ")


def test_reason_is_kept_on_1_line(work, capsys):
    main(args(work), cfg=fake_cfg(work, final_text="a\nlast line\twith  tabs"))
    last = capsys.readouterr().out.rstrip("\n").split("\n")[-1]
    assert last == "STEP: INVALID fake: the last line is not an allowed line: last line with tabs"


@pytest.mark.parametrize("bad", [
    {"runner": "nope"},
    {"timeout": "0"},
    {"timeout": "-1"},
    {"timeout": "soon"},
    {"prompt": "README.md"},
    {"prompt": "no-such-prompt.md"},
])
def test_cli_usage_errors(work, capsys, bad):
    a = args(work, timeout=bad.get("timeout", "30"),
             prompt=ROOT / bad.get("prompt", "prompts/spec-check.md"), runner=bad.get("runner", "fake"))
    code = exit_code(a, cfg=fake_cfg(work, final_text=GOOD))
    out, err = capsys.readouterr()
    assert code == 2
    assert "STEP:" not in out
    assert err
    assert not (work / "run").exists()


def exit_code(argv, cfg) -> int:
    """main's return value, or the code of argparse's SystemExit."""
    try:
        return main(argv, cfg=cfg)
    except SystemExit as e:
        return e.code


def test_missing_work_folder_is_a_usage_error(work):
    with pytest.raises(UsageError, match="work folder"):
        run_step(work / "nowhere", PROMPT, 30, "fake", work / "run", cfg=fake_cfg(work, final_text=GOOD))
    assert not (work / "run").exists()


def test_missing_reply_script_is_a_usage_error(work):
    cfg = {"runners": {"fake": {"adapter": "fake", "model": "m", "script": str(work / "none.json")}}}
    with pytest.raises(UsageError, match="reply script"):
        step(work, cfg)


def test_unknown_key_is_a_usage_error(work):
    cfg = fake_cfg(work, final_text=GOOD)
    cfg["runners"]["fake"]["extra_args"] = ["--anything"]
    with pytest.raises(UsageError, match="unknown key extra_args"):
        step(work, cfg)


def test_module_entry_point_usage_error_exits_2():
    r = subprocess.run([sys.executable, "-m", "runner.step", "--folder", "."],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2
    assert "STEP:" not in r.stdout


def test_module_entry_point_runs(tmp_path):
    """python -m runner.step with the example config's fake runner (skipped when
    a local config exists: a test never reads the owner's local file)."""
    if (ROOT / "config" / "workbench.toml").exists():
        pytest.skip("a local config/workbench.toml exists")
    (tmp_path / "work").mkdir()
    prompt = tmp_path / "echo.md"
    prompt.write_text("The last line of your reply is exactly\n\n```\nECHO: OK\n```\n", encoding="utf-8")
    r = subprocess.run([sys.executable, "-m", "runner.step", "--folder", str(tmp_path / "work"),
                        "--prompt", str(prompt), "--timeout", "30", "--runner", "fake",
                        "--out", str(tmp_path / "run")], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.rstrip("\n").split("\n")[-1] == "STEP: OK fake: ECHO: OK"


# After each wrapped Neon step: the 2 sign-in folders of the step home are gone, never through a
# link, and the nested log of the claude shim is copied to the run folder and summed in the counters.

import runner_fakes  # noqa: E402
from pathlib import Path  # noqa: E402

SIGN_IN = (".gemini/antigravity-cli", ".config/antigravity")
NEON_OK = ('{"event": "result", "result": {"status": "SUCCESS", "response": "x\\n\\nCODE-REVIEW: no findings",'
           ' "usage": {"input_tokens": 1, "output_tokens": 1}}}\n')
NEON_PROMPT = "The last line of your reply is exactly\n\n```\nCODE-REVIEW: <verdict>\n```\n"


@pytest.fixture
def neon(tmp_path, monkeypatch):
    """The antigravity adapter through a fake wrap and a fake agy, with a step home that holds the 2 sign-in
    folders (a copy in each) and another file."""
    (tmp_path / "work").mkdir()
    (tmp_path / "prompt.md").write_text(NEON_PROMPT, encoding="utf-8")
    runner_fakes.install(monkeypatch, tmp_path, "agy")
    runner_fakes.output(monkeypatch, tmp_path, NEON_OK)
    wrap = runner_fakes.install_wrap(monkeypatch, tmp_path)
    home = tmp_path / "work.step" / "home"
    for rel in SIGN_IN:
        (home / rel).mkdir(parents=True)
        (home / rel / "copy").write_text("s\n", encoding="utf-8")
    (home / ".gemini" / "config").mkdir()
    return {"tmp": tmp_path, "home": home, "cfg": {"runners": {"neon": {
        "adapter": "antigravity", "model": "gemini-4-neon-high", "wrap": [wrap, "write"]}}}}


def neon_step(n, timeout=30.0):
    return run_step(n["tmp"] / "work", n["tmp"] / "prompt.md", timeout, "neon", n["tmp"] / "run", cfg=n["cfg"])


@pytest.mark.parametrize("case", ["OK", "FAILED", "TIMEOUT"])
def test_the_2_sign_in_folders_are_gone_after_each_wrapped_neon_step(neon, monkeypatch, case):
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")  # the fake wrap drops "write" and runs agy
    if case == "FAILED":
        monkeypatch.setenv("FAKE_CLI_EXIT", "1")
    if case == "TIMEOUT":
        monkeypatch.setenv("FAKE_CLI_CHILD", str(neon["tmp"] / "child.pid"))
    c = neon_step(neon, timeout=1.0 if case == "TIMEOUT" else 30.0)
    assert c["status"] == case, c
    assert not any(os.path.lexists(neon["home"] / rel) for rel in SIGN_IN)
    assert (neon["home"] / ".gemini" / "config").is_dir()  # the rest of the step home stays


@pytest.mark.parametrize("link", [".gemini", ".config/antigravity"])
def test_the_clean_up_follows_no_link(neon, monkeypatch, link):
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    victim = neon["tmp"] / "victim"
    keep = victim / "antigravity-cli" / "copy" if link == ".gemini" else victim / "copy"
    keep.parent.mkdir(parents=True)
    keep.write_text("keep\n", encoding="utf-8")
    import shutil
    shutil.rmtree(neon["home"] / link)
    (neon["home"] / link).symlink_to(victim)
    assert neon_step(neon)["status"] == "OK"
    assert keep.read_text(encoding="utf-8") == "keep\n"
    assert os.path.islink(neon["home"] / link)


def test_the_nested_log_is_copied_and_summed(neon, monkeypatch):
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    lines = [{"time": "t", "seconds": 2.5, "exit": 0, "status": "SUCCESS", "quota": False, "code_review": "x"},
             {"time": "t", "seconds": 1, "exit": 1, "status": None, "quota": False, "code_review": None},
             {"time": "t", "seconds": 1, "exit": 0, "status": "ERROR", "quota": False, "code_review": None}]
    raw = "".join(json.dumps(x) + "\n" for x in lines) + "not json\n"
    (neon["home"] / ".wb-nested.jsonl").write_text(raw, encoding="utf-8")
    c = neon_step(neon)
    assert c["status"] == "OK"
    assert (neon["tmp"] / "run" / "nested.jsonl").read_text(encoding="utf-8") == raw
    assert c["nested"] == {"calls": 3, "seconds": 4.5, "quota": 0, "failed": 2}
    saved = json.loads((neon["tmp"] / "run" / "counters.json").read_text(encoding="utf-8"))
    assert saved["nested"] == c["nested"] and "nested_note" not in saved


def test_no_nested_log_gives_null(neon, monkeypatch):
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    c = neon_step(neon)
    assert c["nested"] is None and not (neon["tmp"] / "run" / "nested.jsonl").exists()


@pytest.mark.parametrize("case", ["link", "big", "folder"])
def test_a_linked_oversized_or_odd_nested_log_is_not_copied(neon, monkeypatch, case):
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    log = neon["home"] / ".wb-nested.jsonl"
    line = json.dumps({"seconds": 1, "exit": 0, "status": "SUCCESS", "quota": True}) + "\n"
    if case == "link":
        target = neon["tmp"] / "secret.jsonl"
        target.write_text(line, encoding="utf-8")
        log.symlink_to(target)
    elif case == "big":
        log.write_text(line + "x" * (1024 * 1024), encoding="utf-8")
    else:
        log.mkdir()
    c = neon_step(neon)
    assert c["nested"] is None and c["nested_note"] and c["status"] == "OK", c
    assert not (neon["tmp"] / "run" / "nested.jsonl").exists()


def test_a_run_of_another_adapter_has_no_nested_counter(work):
    c = step(work, fake_cfg(work, final_text=GOOD))
    assert "nested" not in c and "quota_resets_at" not in c


def test_a_failed_copy_of_the_nested_log_still_cleans_up_and_writes_the_counters(neon, monkeypatch):
    """Review finding: an error in the copy must not skip the delete of the sign-in copies."""
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    (neon["home"] / ".wb-nested.jsonl").write_text("{}\n", encoding="utf-8")
    real = Path.write_bytes
    def write_bytes(self, data):
        if self.name == "nested.jsonl":
            raise OSError(28, "No space left on device")
        return real(self, data)
    monkeypatch.setattr(Path, "write_bytes", write_bytes)
    c = neon_step(neon)
    assert c["nested"] is None and "No space left" in c["nested_note"]
    assert not any(os.path.lexists(neon["home"] / rel) for rel in SIGN_IN)


@pytest.mark.parametrize("case", ["TIMEOUT", "OK"])
def test_a_failed_reply_write_still_deletes_the_sign_in_copies(neon, monkeypatch, case):
    """Second review finding (High): the delete of the sign-in copies is in a finally block, so that an error after
    the run (here reply.txt on a full disk, after a TIMEOUT too) does not leave the copies in the step home."""
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    turn = {"event": "step_update", "step_update": {"step_index": 1, "step_type": "agent_response",
                                                    "text_delta": "a turn", "state": "DONE"}}
    runner_fakes.output(monkeypatch, neon["tmp"], json.dumps(turn) + "\n" + NEON_OK)  # a reply.txt to write
    if case == "TIMEOUT":
        monkeypatch.setenv("FAKE_CLI_CHILD", str(neon["tmp"] / "child.pid"))
    real = Path.write_bytes
    def write_bytes(self, data):
        if self.name == "reply.txt":
            raise OSError(28, "No space left on device")
        return real(self, data)
    monkeypatch.setattr(Path, "write_bytes", write_bytes)
    with pytest.raises(OSError, match="No space left"):
        neon_step(neon, timeout=1.0 if case == "TIMEOUT" else 30.0)
    assert not any(os.path.lexists(neon["home"] / rel) for rel in SIGN_IN)


def test_a_parse_error_still_deletes_the_sign_in_copies(neon, monkeypatch):
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    from runner.adapters import antigravity
    def boom(stdout, table):
        raise RuntimeError("an unexpected parse error")
    monkeypatch.setattr(antigravity, "parse", boom)
    with pytest.raises(RuntimeError, match="unexpected parse error"):
        neon_step(neon)
    assert not any(os.path.lexists(neon["home"] / rel) for rel in SIGN_IN)


def test_a_credential_in_the_nested_log_is_redacted_in_the_copy(neon, monkeypatch):
    """Second review, round 2 (Medium): the step can write the nested log, and a CODE-REVIEW: line can quote a
    credential; the copy in the run folder holds none, and the counters still read each line."""
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    google = "ya29." + "a0Af" + "x" * 40
    anthropic = "sk-" + "ant-oat01-" + "y" * 40
    ado = "a" * 26 + "b" * 26  # its form takes the character before and after it: a quote of a raw JSON line
    lines = [{"seconds": 1, "exit": 0, "status": "SUCCESS", "quota": False,
              "code_review": f"CODE-REVIEW: the key {google} leaks"},
             {"seconds": 2, "exit": 1, "status": None, "quota": True, "code_review": None},
             {"seconds": 0.5, "exit": 0, "status": "SUCCESS", "quota": False, "code_review": "CODE-REVIEW: " + ado}]
    raw = "".join(json.dumps(x) + "\n" for x in lines) + f"not json {anthropic}\n"
    (neon["home"] / ".wb-nested.jsonl").write_text(raw, encoding="utf-8")
    c = neon_step(neon)
    copy = (neon["tmp"] / "run" / "nested.jsonl").read_text(encoding="utf-8")
    assert google not in copy and anthropic not in copy and ado not in copy and copy.count("<redacted>") == 3, copy
    assert json.loads(copy.splitlines()[0])["code_review"] == "CODE-REVIEW: the key <redacted> leaks"
    assert c["nested"] == {"calls": 3, "seconds": 3.5, "quota": 1, "failed": 1}


def test_a_credential_in_a_json_key_of_the_nested_log_is_redacted_in_the_copy(neon, monkeypatch):
    """Second review, round 4 (Medium): the redaction walked only the values of a JSON line, so a
    credential as a key stayed in the copy."""
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    google = "ya29." + "a0Af" + "k" * 40
    line = {"seconds": 1, "exit": 0, "status": "SUCCESS", "quota": False, "code_review": None, google: "x"}
    (neon["home"] / ".wb-nested.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
    c = neon_step(neon)
    copy = (neon["tmp"] / "run" / "nested.jsonl").read_text(encoding="utf-8")
    assert google not in copy and "<redacted>" in json.loads(copy), copy
    assert c["nested"] == {"calls": 1, "seconds": 1, "quota": 0, "failed": 0}


def test_an_escaped_credential_in_the_nested_log_is_redacted_in_the_copy(neon, monkeypatch):
    """Second review, round 4 (Medium): a line whose raw text matched no form was kept as it was, so a
    credential written with JSON escapes (\\u0079 for y, \\/ for /) stayed in the copy, readable once decoded."""
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    google = "ya29." + "a0Af" + "e" * 40
    refresh = "1/" + "/" + "r" * 30
    review = f"CODE-REVIEW: {google} and {refresh}"
    raw = json.dumps({"seconds": 1, "exit": 0, "status": "SUCCESS", "quota": False, "code_review": review,
                      "notes": ["in a list: " + google]})
    raw = raw.replace("ya29", "\\u0079a29").replace("1//", "1\\/\\/")
    assert google not in raw and refresh not in raw and json.loads(raw)["code_review"] == review
    (neon["home"] / ".wb-nested.jsonl").write_text(raw + "\n", encoding="utf-8")
    c = neon_step(neon)
    copy = (neon["tmp"] / "run" / "nested.jsonl").read_text(encoding="utf-8")
    decoded = json.loads(copy)
    assert google not in json.dumps(decoded) and refresh not in json.dumps(decoded), copy
    assert decoded["code_review"] == "CODE-REVIEW: <redacted> and <redacted>"
    assert decoded["notes"] == ["in a list: <redacted>"]
    assert c["nested"] == {"calls": 1, "seconds": 1, "quota": 0, "failed": 0}


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\u0085"])
def test_a_raw_line_separator_in_a_json_string_does_not_hide_an_escaped_credential(neon, monkeypatch, sep):
    """splitlines() broke a valid JSON line at a raw U+2028, U+2029 or U+0085 inside a string, so each
    half fell back to raw-text redaction and an escaped credential stayed in the copy. JSONL splits on LF only."""
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    google = "ya29." + "a0Af" + "u" * 40
    review = f"CODE-REVIEW: one{sep}two {google}"
    raw = json.dumps({"seconds": 1, "exit": 0, "status": "SUCCESS", "quota": False, "code_review": review},
                     ensure_ascii=False).replace("ya29", "\\u0079a29")
    assert sep in raw and google not in raw and json.loads(raw)["code_review"] == review
    clean = json.dumps({"seconds": 2, "exit": 0, "status": "SUCCESS", "quota": True,
                        "code_review": f"CODE-REVIEW: a{sep}b"}, ensure_ascii=False)  # kept as it is, so the
    (neon["home"] / ".wb-nested.jsonl").write_text(raw + "\n" + clean + "\n",  # counter reads the raw separator
                                                  encoding="utf-8", newline="")
    c = neon_step(neon)
    copy = (neon["tmp"] / "run" / "nested.jsonl").read_text(encoding="utf-8", newline="")
    first, second, rest = copy.split("\n")
    decoded = json.loads(first)
    assert google not in json.dumps(decoded), copy
    assert decoded["code_review"] == f"CODE-REVIEW: one{sep}two <redacted>"
    assert second == clean and rest == ""
    assert c["nested"] == {"calls": 2, "seconds": 3, "quota": 1, "failed": 0}


def test_a_nested_line_with_no_credential_keeps_its_form_in_the_copy(neon, monkeypatch):
    """parses every JSON line: a line with no credential must still be copied byte for byte."""
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    raw = '{"seconds":1,  "exit":0,"status":"SUCCESS","quota":false,"code_review":"CODE-REVIEW: \\u006fk"}\r\n'
    (neon["home"] / ".wb-nested.jsonl").write_text(raw, encoding="utf-8", newline="")
    neon_step(neon)
    assert (neon["tmp"] / "run" / "nested.jsonl").read_bytes() == raw.encode("utf-8")


def test_a_refresh_token_in_the_nested_log_is_redacted():
    """Second review (Critical): the Codex wrap redacts the rt_ refresh-token form on its
    output, but the redaction of the nested log had no such form, so an rt_ token in a CODE-REVIEW: line reached
    nested.jsonl of the run folder. Both a raw-text line and a JSON line with the token escaped lose it."""
    from runner.step import _redact_nested
    token = "rt" + "_" + "Ab3.d-" * 6
    raw = f"not json: the token {token} leaks\n"
    line = json.dumps({"seconds": 1, "exit": 0, "status": None, "quota": False,
                       "code_review": f"CODE-REVIEW: {token}"}).replace("rt_", "\\u0072t_")
    assert token not in line and json.loads(line)["code_review"] == f"CODE-REVIEW: {token}"
    out = _redact_nested((raw + line + "\n").encode("utf-8")).decode("utf-8")
    first, second, rest = out.split("\n")
    assert first == "not json: the token <redacted> leaks" and rest == "", out
    decoded = json.loads(second)
    assert token not in json.dumps(decoded) and decoded["code_review"] == "CODE-REVIEW: <redacted>", out
    word = "CODE-REVIEW: see assert_the_nested_log_is_kept_as_it_is"  # rt_ inside a word is no token
    assert _redact_nested(word.encode("utf-8")).decode("utf-8") == word


# json.loads keeps the last value of a repeated key, and the redaction merged 2 keys that redact
# to the same text; either way the raw line, with its escaped credential, went to nested.jsonl. A line with a
# repeated key, before or after the redaction, becomes {"nested_note": "repeated key"}: 1 failed call.

def test_a_repeated_key_hides_no_token_and_counts_as_1_failed_call(neon, monkeypatch):
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    google = "ya29." + "a0Af" + "q" * 40
    other = "ya29." + "a0Af" + "w" * 40
    escaped = google.replace("ya29", "\\u0079a29")
    repeated = '{"n":"' + escaped + '","n":"ok"}'
    merged = '{"' + escaped + '":"x","' + other.replace("ya29", "\\u0079a29") + '":"y","exit":0}'
    clean = '{"seconds":1,  "exit":0,"status":"SUCCESS","quota":false,"code_review":"CODE-REVIEW: \\u006fk"}'
    assert google not in repeated + merged and json.loads(merged).keys() == {google, other, "exit"}
    raw = repeated + "\n" + merged + "\n" + clean + "\n"
    (neon["home"] / ".wb-nested.jsonl").write_text(raw, encoding="utf-8", newline="")
    c = neon_step(neon)
    copy = (neon["tmp"] / "run" / "nested.jsonl").read_text(encoding="utf-8", newline="")
    first, second, third, rest = copy.split("\n")
    assert not any(t in copy for t in (google, other, escaped)), copy  # json.loads would hide it
    assert json.loads(first) == json.loads(second) == {"nested_note": "repeated key"}
    assert third == clean and rest == ""
    assert c["nested"] == {"calls": 3, "seconds": 1, "quota": 0, "failed": 2}


def test_a_repeated_key_in_a_nested_object_with_no_credential_is_also_the_note(neon, monkeypatch):
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    raw = '{"exit":0,"status":"SUCCESS","x":[{"a":1,"a":2}]}\n'
    (neon["home"] / ".wb-nested.jsonl").write_text(raw, encoding="utf-8", newline="")
    c = neon_step(neon)
    copy = (neon["tmp"] / "run" / "nested.jsonl").read_text(encoding="utf-8")
    assert json.loads(copy) == {"nested_note": "repeated key"}
    assert c["nested"] == {"calls": 1, "seconds": 0, "quota": 0, "failed": 1}


# a nested line that is not valid JSON (a trailing comma, an int past the
# digit limit of Python, deep nesting) was redacted as raw text, so a JSON escape hid the credential from each
# form. Such a line with a backslash becomes {"nested_note": "not JSON"}: 1 failed call. With none, clean() stays.

@pytest.mark.parametrize("shape", ["trailing comma", "big int", "deep nesting"])
def test_a_line_that_is_not_json_with_an_escaped_token_becomes_the_note(neon, monkeypatch, shape):
    monkeypatch.setenv("FAKE_WRAP_SKIP", "1")
    google = "ya29." + "a0Af" + "n" * 40
    escaped = google.replace("ya29", "\\u0079a29")
    if shape == "trailing comma":
        bad = '{"exit":0,"status":"SUCCESS","code_review":"CODE-REVIEW: ' + escaped + '",}'
    elif shape == "big int":
        bad = '{"exit":0,"status":"SUCCESS","n":' + "9" * 5000 + ',"code_review":"' + escaped + '"}'
    else:
        bad = "[" * 100000 + '"' + escaped + '"' + "]" * 100000
    with pytest.raises((ValueError, RecursionError)):
        json.loads(bad)
    assert google not in bad
    clean = '{"seconds":1,"exit":0,"status":"SUCCESS","quota":false,"code_review":null}'
    (neon["home"] / ".wb-nested.jsonl").write_text(bad + "\n" + clean + "\n", encoding="utf-8", newline="")
    c = neon_step(neon)
    copy = (neon["tmp"] / "run" / "nested.jsonl").read_text(encoding="utf-8", newline="")
    first, second, rest = copy.split("\n")
    assert google not in copy and escaped not in copy and "a0Af" not in copy, copy[:200]
    assert json.loads(first) == {"nested_note": "not JSON"}
    assert second == clean and rest == ""
    assert c["nested"] == {"calls": 2, "seconds": 1, "quota": 0, "failed": 1}


def test_a_line_that_is_not_json_with_no_backslash_is_still_redacted_as_raw_text():
    from runner.step import _redact_nested
    google = "ya29." + "a0Af" + "m" * 40
    raw = '{"exit":0,"code_review":"CODE-REVIEW: ' + google + '",}\nplain text, no token\n'
    assert _redact_nested(raw.encode("utf-8")).decode("utf-8") == \
        '{"exit":0,"code_review":"CODE-REVIEW: <redacted>",}\nplain text, no token\n'
