"""wb doctor, a preflight of the host, and wb intake refuses on a doctor FAIL.

Each test has a temp config, a temp PATH folder that holds the only CLIs (a fake claude and a fake git) and no
network: the fake git answers `remote get-url origin` and `ls-remote` as FAKE_LS tells it.
"""

from __future__ import annotations

import base64
import json
import os
import stat
import sys
import uuid

import pytest

from conftest import ROOT
from wb import doctor, state
from wb.cli import main
from wb_fakes import SPEC, make_cfg

pytestmark = [pytest.mark.real_doctor,
              pytest.mark.skipif(sys.platform == "win32", reason="the fake CLIs are POSIX scripts")]

FAKE_GIT = """#!{python}
import json, os, sys
a = sys.argv[1:]
while a and a[0] in ("--no-replace-objects", "-c"):  # the options of wb/guard.py GIT
    a = a[2:] if a[0] == "-c" else a[1:]
if a[:3] == ["remote", "get-url", "origin"]:
    print(os.environ["FAKE_ORIGIN"])
    sys.exit(0)
if a[:1] == ["ls-remote"]:
    with open(os.environ["FAKE_GIT_LOG"], "a") as f:
        f.write(json.dumps(a) + "\\n")
    how = os.environ.get("FAKE_LS", "ok")
    if how == "128":
        sys.stderr.write("fatal: repository not found\\n")
        sys.exit(128)
    if how == "url":
        sys.stderr.write("fatal: unable to access '" + a[-2] + "/': error\\n")
        sys.exit(128)
    if how == "sleep":
        import time
        time.sleep(5)
    if how == "leak":
        import base64
        token = open(os.environ["FAKE_TOKEN_FILE"]).read().strip()
        basic = base64.b64encode(("x-access-token:" + token).encode()).decode()
        sys.stderr.write(json.dumps(dict(os.environ)) + " " + token + " " + basic + " " + token + "\\n")
        sys.exit(128)
    print("1" * 40 + "\\trefs/heads/" + ("other" if how == "other" else
                                               "feature/" + a[-1] if how == "feature" else a[-1]))
    sys.exit(0)
sys.exit(99)
"""


def executable(path, text="#!/bin/sh\nexit 0\n"):
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A host where each check passes: 1 role on a claude runner, 1 [repos] name, a token file of mode 0600."""
    cfg, personas = make_cfg(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable(bin_dir / "claude")
    executable(bin_dir / "git", FAKE_GIT.format(python=sys.executable))
    token = "wbtest" + uuid.uuid4().hex
    token_file = tmp_path / "push-token"
    token_file.write_text(token + "\n", encoding="utf-8")
    token_file.chmod(0o600)
    cfg["runners"]["cli"] = {"adapter": "claude", "model": "m"}
    cfg["runners"]["small"] = {"adapter": "codex", "model": "m"}
    personas["roles"]["builder"]["runner"] = "cli"
    cfg["repos"] = {"site": "https://github.com/example/site.git"}
    cfg["delivery"]["push_token_file"] = str(token_file)
    cfg["work"]["base"] = "main"
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("FAKE_ORIGIN", "https://github.com/example/runner.git")
    monkeypatch.setenv("FAKE_GIT_LOG", str(tmp_path / "git.log"))
    monkeypatch.setenv("FAKE_TOKEN_FILE", str(token_file))
    return {"cfg": cfg, "personas": personas, "bin": bin_dir, "token": token, "token_file": token_file,
            "tmp": tmp_path}


def found(host, repo=None, url=None) -> dict:
    return dict(doctor.checks(host["cfg"], host["personas"], repo, url))


def doctor_cli(host, capsys, *extra, cfg=None):
    code = main(["doctor", *extra], cfg=cfg or host["cfg"], personas=host["personas"])
    out = capsys.readouterr()
    return code, out.out.splitlines(), out.err


# AC 1: each check passes and fails

def test_all_checks_pass_on_a_good_host(host):
    assert doctor.checks(host["cfg"], host["personas"]) == [(name, []) for name in doctor.CHECKS]
    assert doctor.problems(host["cfg"], host["personas"], "site") == []


def test_config_bad_toml_fails_and_stops_the_later_checks(host, capsys):
    bad = host["tmp"] / "workbench.toml"
    bad.write_text("[state\nhome = 1\n", encoding="utf-8")
    code, out, _ = doctor_cli(host, capsys, cfg=str(bad))
    assert code == 1
    assert out[0].startswith("DOCTOR: FAIL config: cannot read config ") and out[1:] == ["DOCTOR: FAIL 1"]


def test_config_bad_value_fails_and_stops_the_later_checks(host):
    host["personas"]["roles"]["builder"]["small_runner"] = "nope"  # main's check_small_runner: a usage error
    host["cfg"]["delivery"]["push_token_file"] = "relative"  # a later check that would fail: not run
    assert [name for name, _ in doctor.checks(host["cfg"], host["personas"])] == ["config"]
    assert doctor.problems(host["cfg"], host["personas"]) == ["config: unknown runner: nope (configured: "
                                                              + ", ".join(sorted(host["cfg"]["runners"])) + ")"]


def test_runners_role_names_a_missing_table(host):
    host["personas"]["roles"]["reviewer"]["runner"] = "nope"
    assert found(host)["runners"] == ["role reviewer: runner nope: unknown runner: nope (configured: "
                                      + ", ".join(sorted(host["cfg"]["runners"])) + ")"]


def test_runners_cli_not_on_path(host):
    (host["bin"] / "claude").unlink()
    assert found(host)["runners"] == [f"role builder: runner cli: claude is not on PATH ({host['bin']})"]


def test_runners_small_runner_cli_not_on_path(host):
    host["personas"]["roles"]["builder"]["small_runner"] = "small"  # a table that exists: no config FAIL
    assert found(host)["runners"] == [f"role builder small_runner: runner small: codex is not on PATH"
                                      f" ({host['bin']})"]
    executable(host["bin"] / "codex")
    assert found(host)["runners"] == []


@pytest.mark.parametrize("key", ["option_runner", "low_runner"])
def test_runners_other_builder_keys_are_checked(host, key):
    host["personas"]["roles"]["builder"][key] = "small"
    assert found(host)["runners"] == [f"role builder {key}: runner small: codex is not on PATH ({host['bin']})"]


def test_runners_third_reviewer_only_with_the_switch_on(host):
    host["personas"]["roles"]["third-reviewer"] = {"persona": "p", "runner": "small"}  # codex: not on PATH
    host["cfg"].setdefault("review", {})["third_reviewer"] = False
    assert found(host)["runners"] == []
    host["cfg"]["review"]["third_reviewer"] = True
    assert found(host)["runners"] == [f"role third-reviewer: runner small: codex is not on PATH ({host['bin']})"]


def test_runners_agentic_reviewer_is_not_checked(host):
    host["personas"]["roles"]["agentic-reviewer"] = {"persona": "p", "runner": "small"}  # no stage runs it
    host["cfg"].setdefault("review", {})["third_reviewer"] = True
    assert found(host)["runners"] == []


def test_runners_a_table_that_no_role_names_is_not_checked(host):
    host["cfg"]["runners"]["unused"] = {"adapter": "opencode", "model": "m"}
    assert found(host)["runners"] == []


def test_runners_adapter_fake_is_not_checked(host):
    host["cfg"]["runners"]["fake-reviewer"]["command"] = "no-such-cli"  # the roles of make_cfg run on fake
    assert found(host)["runners"] == []


def test_runners_wrap_missing(host):
    wrap = host["bin"] / "wrapper"
    host["cfg"]["runners"]["cli"]["wrap"] = [str(wrap)]
    assert found(host)["runners"] == [f"role builder: runner cli: the wrap {wrap} is not an executable file"]
    executable(wrap)
    assert found(host)["runners"] == []


def test_repository_ls_remote_exit_128(host, monkeypatch):
    monkeypatch.setenv("FAKE_LS", "128")
    assert found(host, "site")["repository"] == [
        "git ls-remote of the repository site failed (exit 128): fatal: repository not found"]


def test_repository_no_base_line(host, monkeypatch):
    monkeypatch.setenv("FAKE_LS", "other")
    assert found(host)["repository"] == ["the origin of the code clone has no branch main"]


def test_repository_calls_ls_remote_of_the_url_that_run_next_clones(host, monkeypatch):
    monkeypatch.setattr("wb.push.GITHUB", "https://forge.invalid")
    assert found(host)["repository"] == [] and found(host, "site")["repository"] == []
    calls = [json.loads(line) for line in (host["tmp"] / "git.log").read_text().splitlines()]
    assert calls == [["ls-remote", "--heads", "https://forge.invalid/example/runner.git", "main"],
                     ["ls-remote", "--heads", "https://forge.invalid/example/site.git", "main"]]


def test_repository_no_git_on_path(host):
    (host["bin"] / "git").unlink()
    assert found(host)["repository"][0].startswith("the origin of the code clone: [Errno 2]")


def test_repository_reasons_hold_no_login_of_the_url(host, monkeypatch):
    monkeypatch.setenv("FAKE_ORIGIN", "https://someone:pw" + uuid.uuid4().hex + "@git.example/x.git")
    monkeypatch.setenv("FAKE_LS", "url")
    assert found(host)["repository"] == ["git ls-remote of the origin of the code clone failed (exit 128): fatal:"
                                         " unable to access 'https://***@git.example/x.git/': error"]
    monkeypatch.setenv("FAKE_LS", "sleep")
    monkeypatch.setattr(doctor, "LS_REMOTE_TIMEOUT", 0.5)
    assert found(host)["repository"] == ["git ls-remote of the origin of the code clone timed out after 0.5 s"]


def test_repository_unknown_name(host):
    assert found(host, "nope")["repository"] == ["unknown repository 'nope': the config [repos] names site"]


def test_repository_a_push_error_is_the_reason(host):
    host["token_file"].write_text("", encoding="utf-8")  # a regular 0600 file: the token check passes, the read fails
    assert found(host)["repository"] == ["the origin of the code clone: the push token file can not be read"]


def test_repository_a_token_file_that_is_not_utf8_is_a_fail(host, capsys):
    host["token_file"].write_bytes(b"\xff\xfe" + host["token"].encode() + b"\xff\n")
    assert found(host)["repository"] == ["the origin of the code clone: the push token file can not be read"]
    assert found(host, "site")["repository"] == ["the repository site: the push token file can not be read"]
    code, out, err = doctor_cli(host, capsys)
    assert code == 1 and "DOCTOR: FAIL repository: the origin of the code clone: the push token file can not be" \
        " read" in out and host["token"] not in "\n".join(out) + err


def test_repository_checks_a_given_url_also_with_no_name_in_the_config(host, monkeypatch):
    monkeypatch.setattr("wb.push.GITHUB", "https://forge.invalid")
    url = "https://github.com/example/stored.git"
    assert found(host, url=url)["repository"] == [] and found(host, "gone", url=url)["repository"] == []
    calls = [json.loads(line) for line in (host["tmp"] / "git.log").read_text().splitlines()]
    assert calls == [["ls-remote", "--heads", "https://forge.invalid/example/stored.git", "main"]] * 2
    monkeypatch.setenv("FAKE_LS", "128")
    assert found(host, "gone", url=url)["repository"] == [
        "git ls-remote of the repository gone failed (exit 128): fatal: repository not found"]


def test_token_mode_0644(host):
    host["token_file"].chmod(0o644)
    assert found(host)["push token"] == [
        f"the push token file must have mode 0600 (no group or other bit): {host['token_file']}"]


def test_token_missing(host):
    host["token_file"].unlink()
    assert found(host)["push token"] == [
        f"cannot stat the push token file {host['token_file']}: No such file or directory"]


def test_token_not_a_regular_file_or_not_absolute(host):
    host["token_file"].unlink()
    host["token_file"].mkdir(mode=0o700)
    assert found(host)["push token"] == [f"the push token file is not a regular file: {host['token_file']}"]
    host["cfg"]["delivery"]["push_token_file"] = "push-token"
    assert found(host)["push token"] == ["the config has no absolute delivery.push_token_file"]


def test_token_check_never_opens_the_file(host, monkeypatch):
    import builtins
    real = builtins.open
    monkeypatch.setattr(builtins, "open", lambda f, *a, **k: pytest.fail("opened") if str(f) == str(
        host["token_file"]) else real(f, *a, **k))
    assert doctor._push_token(host["cfg"]) == []


def test_state_home_not_writable(host, monkeypatch):
    real, home = os.access, host["tmp"] / "state"
    monkeypatch.setattr(os, "access", lambda p, mode, **k: False if str(p) == str(home) else real(p, mode, **k))
    assert found(host)["state home"] == [f"the state home {home} is not writable by this process ({home})"]


def test_work_home_not_made_yet_checks_its_nearest_folder(host, monkeypatch):
    real, tmp = os.access, host["tmp"]
    assert not (tmp / "work").exists()
    monkeypatch.setattr(os, "access", lambda p, mode, **k: False if str(p) == str(tmp) else real(p, mode, **k))
    assert found(host)["state home"] == [f"the work home {tmp / 'work'} is not writable by this process ({tmp})"]


# AC 3: no secret in the output

def test_no_output_holds_the_token(host, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_LS", "leak")
    code, out, err = doctor_cli(host, capsys)
    basic = base64.b64encode(f"x-access-token:{host['token']}".encode()).decode()
    text = "\n".join(out) + err
    assert code == 1 and any(line.startswith("DOCTOR: FAIL repository: git ls-remote") for line in out)
    assert "***" in text  # the fake git did echo them
    assert host["token"] not in text and basic not in text
    # the fake git prints both last too, so the 400-character cut of clean can not hide them
    assert "*** *** ***" in text
    assert not [line for line in [*out, *err.splitlines()] if host["token"] in line or basic in line]


# AC 4: the command and the README

# Rework round 2

def test_a_fifo_token_path_fails_at_once_and_is_never_opened(host):
    """A FIFO of mode 0600 at the token path: the push token check runs first, so no read of it blocks."""
    import threading
    host["token_file"].unlink()
    os.mkfifo(host["token_file"], 0o600)
    result = {}
    t = threading.Thread(target=lambda: result.update(found(host, "site")), daemon=True)
    t.start()
    t.join(10)
    if t.is_alive():  # the doctor blocks on the FIFO: open it for write so that its read ends
        os.close(os.open(host["token_file"], os.O_WRONLY | os.O_NONBLOCK))
        t.join(10)
        pytest.fail("the doctor blocked on a FIFO at the push token path")
    assert result["push token"] == [f"the push token file is not a regular file: {host['token_file']}"]
    assert result["repository"] == ["skipped, the push token check failed"]
    assert not (host["tmp"] / "git.log").exists()  # no ls-remote ran


def test_a_failed_token_check_skips_the_repository_check(host, capsys):
    host["token_file"].chmod(0o644)
    code, out, _ = doctor_cli(host, capsys)
    assert code == 1 and out == ["DOCTOR: ok config", "DOCTOR: ok runners",
                                 "DOCTOR: FAIL repository: skipped, the push token check failed",
                                 f"DOCTOR: FAIL push token: the push token file must have mode 0600 (no group or"
                                 f" other bit): {host['token_file']}", "DOCTOR: ok state home", "DOCTOR: FAIL 2"]
    assert not (host["tmp"] / "git.log").exists()


@pytest.mark.parametrize("role", ["architect", "product-owner", "agentic-reviewer"])
def test_runners_a_role_that_wb_does_not_run_is_not_checked(host, role):
    host["personas"]["roles"][role] = {"persona": "p", "runner": "small"}  # codex: not on PATH
    assert found(host)["runners"] == []
    host["personas"]["roles"][role] = {"persona": "p", "runner": "nope"}  # no such table
    assert found(host)["runners"] == []


def test_runners_each_stage_role_is_checked(host):
    from wb import machine
    for role in {r for roles in machine.STAGE_ROLES.values() for r in roles}:
        host["personas"]["roles"][role] = {"persona": "p", "runner": "small"}
        assert found(host)["runners"] == [f"role {role}: runner small: codex is not on PATH ({host['bin']})"]
        host["personas"]["roles"][role] = {"persona": "p", "runner": "cli"}


def test_repository_a_base_that_is_only_the_end_of_a_branch_name_is_a_fail(host, monkeypatch):
    monkeypatch.setenv("FAKE_LS", "feature")  # only refs/heads/feature/main comes back
    assert found(host, "site")["repository"] == ["the repository site has no branch main"]


def test_repository_a_url_that_does_not_parse_has_its_own_reason(host, monkeypatch):
    def no_parse(folder, url=None):
        raise doctor.push.PushError("origin of the work folder is not a GitHub repository")
    monkeypatch.setattr(doctor.push, "repo", no_parse)
    assert found(host, "site")["repository"] == ["the repository site: the repository URL can not be read"]
    assert not (host["tmp"] / "git.log").exists()


def test_all_ok_prints_ok_lines_and_exit_0(host, capsys):
    assert doctor_cli(host, capsys) == (0, [f"DOCTOR: ok {name}" for name in doctor.CHECKS] + ["DOCTOR: OK"], "")
    assert doctor_cli(host, capsys, "--repo", "site")[0] == 0


def test_fails_print_fail_n_and_exit_1(host, capsys, monkeypatch):
    (host["bin"] / "claude").unlink()
    monkeypatch.setenv("FAKE_LS", "other")
    host["personas"]["roles"]["reviewer"]["runner"] = "nope"
    code, out, _ = doctor_cli(host, capsys)
    assert code == 1
    assert [line.split(":")[1].strip() for line in out[:-1]] == ["ok config", "FAIL runners", "FAIL runners",
                                                                 "FAIL repository", "ok push token", "ok state home"]
    assert out[-1] == "DOCTOR: FAIL 3"


def test_readme_has_doctor_row_and_intake_sentence():
    text = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    rows = {line.split("|")[1].strip(): line for line in text.splitlines() if line.startswith("| `")}
    assert "DOCTOR: OK" in rows["`doctor`"] and "DOCTOR: FAIL <n>" in rows["`doctor`"]
    assert "refuses on a doctor FAIL" in rows["`intake`"]


# AC 2: intake refuses on a doctor FAIL

def test_intake_refuses_on_a_doctor_fail(tmp_path, capsys, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    seen = []
    monkeypatch.setattr(doctor, "problems", lambda c, p, repo=None, url=None: seen.append((p, repo)) or ["runners: x"])
    code = main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas)
    out = capsys.readouterr().out.splitlines()
    assert (code, out) == (1, ["doctor: runners: x", "WB: INTAKE REFUSE 7 - 1 problems"])
    assert seen == [(personas, None)]
    assert not state.exists(cfg, "7") and not (tmp_path / "state" / "7" / "state.json").exists()
    assert not (tmp_path / "state" / "events.jsonl").exists()


def test_intake_doctor_lines_come_first_and_get_the_repo(tmp_path, capsys, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    cfg["repos"] = {"site": "https://github.com/example/site.git"}
    seen = []
    monkeypatch.setattr(doctor, "problems", lambda c, p, repo=None, url=None: seen.append(repo) or ["push token: y"])
    spec = tmp_path / "spec.md"
    spec.write_text(SPEC.read_text(encoding="utf-8").replace("## Story", "## The story"), encoding="utf-8")
    assert main(["intake", str(spec), "--id", "7", "--repo", "site"], cfg=cfg, personas=personas) == 1
    assert capsys.readouterr().out.splitlines() == ["doctor: push token: y", "a section is missing: ## Story",
                                                    "WB: INTAKE REFUSE 7 - 2 problems"]
    assert seen == ["site"]


def test_intake_with_no_doctor_fail_is_as_today(tmp_path, capsys, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(doctor, "problems", lambda c, p, repo=None, url=None: [])
    assert main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas) == 0
    assert capsys.readouterr().out.splitlines() == ["NOTE: no ruling check is configured", "WB: INTAKE OK 7"]
    assert state.load(cfg, "7")["stage"] == "spec-check"


def test_an_amendment_with_no_repo_checks_the_repo_of_the_item(tmp_path, capsys, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    cfg["repos"] = {"site": "https://github.com/example/site.git"}
    seen = []
    monkeypatch.setattr(doctor, "problems", lambda c, p, repo=None, url=None: seen.append(repo) or [])
    assert main(["intake", str(SPEC), "--id", "7", "--repo", "site"], cfg=cfg, personas=personas) == 0
    st = state.load(cfg, "7")
    st["status"] = "waiting"
    state.save(cfg, st)
    assert main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas) == 0
    assert seen == ["site", "site"]


def test_intake_with_an_unknown_repo_gives_1_line(host, capsys):
    code = main(["intake", str(SPEC), "--id", "7", "--repo", "nope"], cfg=host["cfg"], personas=host["personas"])
    assert (code, capsys.readouterr().out.splitlines()) == (1, [
        "unknown repository 'nope': the config [repos] names site", "WB: INTAKE REFUSE 7 - 1 problems"])


@pytest.mark.parametrize("now", [{"other": "https://github.com/example/other.git"},
                                 {"site": "https://github.com/example/moved.git"}])
def test_an_amendment_with_no_repo_checks_the_stored_url(tmp_path, capsys, monkeypatch, now):
    """The URL that intake keeps and run-next clones, also when [repos] no longer maps the name to it."""
    cfg, personas = make_cfg(tmp_path)
    cfg["repos"] = {"site": "https://github.com/example/site.git"}
    seen = []
    monkeypatch.setattr(doctor, "problems", lambda c, p, repo=None, url=None: seen.append((repo, url)) or [])
    assert main(["intake", str(SPEC), "--id", "7", "--repo", "site"], cfg=cfg, personas=personas) == 0
    st = state.load(cfg, "7")
    st["status"] = "waiting"
    state.save(cfg, st)
    cfg["repos"] = now
    assert main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas) == 0
    assert seen == [("site", None), ("site", "https://github.com/example/site.git")]
    assert state.load(cfg, "7")["work"]["url"] == "https://github.com/example/site.git"


def test_an_amendment_of_an_item_with_no_url_checks_the_origin(tmp_path, capsys, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    seen = []
    monkeypatch.setattr(doctor, "problems", lambda c, p, repo=None, url=None: seen.append((repo, url)) or [])
    assert main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas) == 0
    st = state.load(cfg, "7")
    st["status"] = "waiting"
    state.save(cfg, st)
    assert main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas) == 0
    assert seen == [(None, None), (None, None)]


# the 6th check, ado token, last and only when [ado] is on

def ado_on(host):
    path = host["tmp"] / "ado-token"
    path.write_text("wbtest" + uuid.uuid4().hex + "\n", encoding="utf-8")  # built at run time
    path.chmod(0o600)
    host["cfg"]["ado"] = {"enabled": True, "org_url": "https://dev.azure.com/example/", "project": "Example",
                          "token_file": str(path)}
    return path


def test_ado_token_check_passes_last_when_on(host, capsys):
    ado_on(host)
    assert doctor.checks(host["cfg"], host["personas"]) == [(name, []) for name in doctor.CHECKS] + [("ado token", [])]
    assert doctor_cli(host, capsys)[1][-2:] == ["DOCTOR: ok ado token", "DOCTOR: OK"]


@pytest.mark.parametrize("case", ["relative", "missing", "group_readable", "bad_org_url"])
def test_ado_token_check_fails(host, capsys, case):
    path = ado_on(host)
    ado = host["cfg"]["ado"]
    if case == "relative":
        ado["token_file"] = "ado-token"
        reasons = ["the config has no absolute ado.token_file"]
    elif case == "missing":
        path.unlink()
        reasons = [f"cannot stat the ADO token file {path}: No such file or directory"]
    elif case == "group_readable":
        path.chmod(0o640)
        reasons = [f"the ADO token file must have mode 0600 (no group or other bit): {path}"]
    else:
        ado["org_url"] = "http://dev.azure.com/example/"
        reasons = ["the config has no https://dev.azure.com/ org_url"]
    found = doctor.checks(host["cfg"], host["personas"])
    assert found == [(name, []) for name in doctor.CHECKS] + [("ado token", reasons)]
    assert doctor.problems(host["cfg"], host["personas"]) == [f"ado token: {r}" for r in reasons]  # intake refuses
    code, out, _ = doctor_cli(host, capsys)
    assert code == 1 and out[-2:] == [f"DOCTOR: FAIL ado token: {reasons[0]}", "DOCTOR: FAIL 1"]


@pytest.mark.parametrize("table", [{"enabled": False, "token_file": "relative"}, {}, {"enabled": "yes"}])
def test_ado_off_keeps_the_5_checks(host, table):
    host["cfg"]["ado"] = table
    assert doctor.checks(host["cfg"], host["personas"]) == [(name, []) for name in doctor.CHECKS]
