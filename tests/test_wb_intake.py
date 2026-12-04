"""wb intake refuses a spec that breaks docs/specs.md, 1 line
for each problem; a pass creates the tracker item and the state at stage 2."""

from __future__ import annotations

import hashlib
import subprocess
import sys

import pytest

from conftest import ROOT
from wb import machine, state, tracker
from wb.cli import main
from wb_fakes import SPEC, make_cfg

GOOD = SPEC.read_text(encoding="utf-8").replace("\r\n", "\n")


@pytest.fixture
def env(tmp_path):
    return make_cfg(tmp_path)


def run(env, capsys, spec, item="7", *extra):
    cfg, personas = env
    code = main(["intake", str(spec), "--id", item, *extra], cfg=cfg, personas=personas)
    return code, capsys.readouterr().out.splitlines()


def write(tmp_path, text, name="spec.md"):
    p = tmp_path / name
    p.write_bytes(text.encode("utf-8"))
    return p


def test_the_generic_fixture_passes(env, capsys, tmp_path):
    cfg, _ = env
    code, out = run(env, capsys, SPEC)
    assert (code, out) == (0, ["NOTE: no ruling check is configured", "WB: INTAKE OK 7"])
    st = state.load(cfg, "7")
    assert (st["stage"], st["status"], st["tier"], st["size"]) == ("spec-check", "running", "Medium", "Small")
    assert st["limits"] == {"usd": 40.0, "hours": 2.0, "rounds": 2}
    assert st["spec"] == {"path": str(SPEC.resolve()), "sha256": hashlib.sha256(SPEC.read_bytes()).hexdigest()}
    assert st["work"] == {"folder": str(tmp_path / "work" / "7"), "branch": "feature/7", "base": "main",
                          "repo": "default", "url": None}
    item = tracker.make(cfg).get("7")
    assert (item["title"], item["state"]) == ("A greeting on the start page", "In Review")


def test_branch_option(env, capsys):
    cfg, _ = env
    assert run(env, capsys, SPEC, "7", "--branch", "topic/greeting")[0] == 0
    assert state.load(cfg, "7")["work"]["branch"] == "topic/greeting"


BROKEN = {
    "too large": GOOD + "\n" + "x" * 8 * 1024,
    "no title": GOOD.replace("# A greeting on the start page\n", ""),
    "no status": GOOD.replace("**Status:** Checked. ", ""),
    "no work item": GOOD.replace("**Work item:** an example link.", ""),
    "no tier": GOOD.replace("**Tier:** Medium (a page that a reader sees). ", ""),
    "no size": GOOD.replace("**Size:** Small, $40, 2 hours, 2 rework rounds.", ""),
    "no retire list": GOOD.replace("**Tests that the item can retire:** none.\n", ""),
    "no story": GOOD.replace("## Story", "## The story"),
    "no rulings": GOOD.replace("## Rulings\n", ""),
    "no acceptance criteria": GOOD.replace("## Acceptance criteria", "## ACs"),
    "no non-goals": GOOD.replace("## Non-goals", "## Not in scope"),
    "no checks": GOOD.replace("## Checks (Medium tier)", "## Tests"),
    "no delivery": GOOD.replace("## Delivery", "## Shipping"),
    "bad tier": GOOD.replace("**Tier:** Medium", "**Tier:** Severe"),
    "bad size": GOOD.replace("**Size:** Small, $40", "**Size:** Large, $40"),
    "size with no dollars": GOOD.replace("Small, $40, 2 hours", "Small, 2 hours"),
    "an AC with no proof": GOOD.replace(' *Proof:* a page test finds the text.', ""),
    "a continued AC with no proof": GOOD.replace(" *Proof:* the existing page tests pass.", ""),
    "an open questions heading": GOOD.replace("## Delivery", "## Open questions\n\nNone yet.\n\n## Delivery"),
    "a TBD": GOOD.replace("The greeting is plain text.", "The colour is TBD."),
    "a TODO": GOOD.replace("A greeting in other languages.", "TODO: list them."),
}


@pytest.mark.parametrize("case", sorted(BROKEN))
def test_each_rule_refuses(env, capsys, tmp_path, case):
    cfg, _ = env
    code, out = run(env, capsys, write(tmp_path, BROKEN[case]))
    assert code == 1
    assert out[-1] == "WB: INTAKE REFUSE 7 - 1 problems", out
    assert len(out) == 2
    assert not state.exists(cfg, "7")
    assert not (tmp_path / "state" / "7" / "tracker.json").exists()


def test_problem_lines_name_the_rule(env, capsys, tmp_path):
    text = BROKEN["a TBD"].replace("## Rulings", "## Ruled").replace("*Proof:* a page", "a page")
    code, out = run(env, capsys, write(tmp_path, text))
    assert code == 1
    assert out == ["a section is missing: ## Rulings", "AC 1 has no *Proof:*",
                   "line 14: an open-question mark: TBD", "WB: INTAKE REFUSE 7 - 3 problems"]


@pytest.mark.parametrize("ok", ["a todo list in lower case", "TODOS", "`TBD` in code", "the TBDs"])
def test_only_a_whole_word_outside_code_is_a_mark(env, capsys, tmp_path, ok):
    code, _ = run(env, capsys, write(tmp_path, GOOD.replace("The greeting is plain text.", ok)))
    assert code == 0


def test_a_spec_at_the_limit_passes(env, capsys, tmp_path):
    text = GOOD + "\n" + "x" * (8 * 1024 - len(GOOD.encode("utf-8")) - 1)
    assert len(text.encode("utf-8")) == 8 * 1024
    assert run(env, capsys, write(tmp_path, text))[0] == 0


def test_a_new_intake_of_a_running_item_is_refused(env, capsys):
    assert run(env, capsys, SPEC)[0] == 0
    code, out = run(env, capsys, SPEC)
    assert code == 1
    assert "exists and does not wait" in out[0]


def test_a_new_intake_of_a_waiting_item_restarts_the_spec_check(env, capsys, tmp_path):
    cfg, _ = env
    assert run(env, capsys, SPEC)[0] == 0
    st = state.load(cfg, "7")
    st.update(stage="spec-check", status="waiting", question={"case": 2, "text": "q", "run_folder": None})
    st["usd"] = 3.0
    state.save(cfg, st)
    amended = write(tmp_path, GOOD.replace("Small, $40", "Small, $30"))
    assert run(env, capsys, amended)[0] == 0
    st = state.load(cfg, "7")
    assert (st["stage"], st["status"], st["question"], st["usd"]) == ("spec-check", "running", None, 3.0)
    assert st["limits"]["usd"] == 30.0
    assert st["spec"]["sha256"] == hashlib.sha256(amended.read_bytes()).hexdigest()
    assert tracker.make(cfg).get("7")["state"] == "In Review"


@pytest.mark.parametrize("argv", [["intake", "spec.md", "--id", "../x"],
                                  ["intake", "no-such-spec.md", "--id", "7"],
                                  ["intake", "spec.md", "--id", "7", "--branch", "a;b"]])
def test_usage_errors_exit_2(env, capsys, tmp_path, monkeypatch, argv):
    cfg, personas = env
    write(tmp_path, GOOD)
    monkeypatch.chdir(tmp_path)
    assert main(argv, cfg=cfg, personas=personas) == 2
    assert capsys.readouterr().err.startswith("wb: ")


def test_module_entry_point(tmp_path):
    """python -m wb with the example config (skipped when a local config exists)."""
    if (ROOT / "config" / "workbench.toml").exists():
        pytest.skip("a local config/workbench.toml exists")
    # python -m wb, with the doctor faked to no FAIL in the child (the fixture fine_doctor covers this process only)
    child = ("import runpy, sys; from wb import doctor; doctor.problems = lambda *a, **k: [];"
             " sys.argv = ['wb', *sys.argv[1:]]; runpy.run_module('wb', run_name='__main__', alter_sys=True)")
    r = subprocess.run([sys.executable, "-c", child, "intake", str(write(tmp_path, BROKEN["a TBD"])),
                        "--id", "7"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 1, r.stderr
    assert r.stdout.splitlines()[-1] == "WB: INTAKE REFUSE 7 - 1 problems"


def test_a_new_intake_voids_the_approvals(env, capsys):
    """Code review: an approval was given for the old spec."""
    cfg, _ = env
    assert run(env, capsys, SPEC)[0] == 0
    st = state.load(cfg, "7")
    st.update(status="waiting", question={"case": 2, "text": "q", "run_folder": None},
              approvals=[{"kind": "high", "head": "a" * 40, "time": "T1"},
                         {"kind": "merge", "head": "b" * 40, "time": "T2", "void": "T3"}])
    state.save(cfg, st)
    assert run(env, capsys, SPEC)[0] == 0
    a = state.load(cfg, "7")["approvals"]
    assert a[0]["void"] and a[1]["void"] == "T3"


# a high approval of the spec stays valid when a new intake only appends to it

ANSWERS = "\n## Answers to the spec check\n\n1. A.\n"


def approved_then(env, capsys, tmp_path, new_text, extra=()):
    """Intake GOOD, add a high approval of its bytes and the extra approvals, then intake new_text."""
    cfg, _ = env
    spec = write(tmp_path, GOOD)
    assert run(env, capsys, spec)[0] == 0
    data = spec.read_bytes()
    st = state.load(cfg, "7")
    st.update(status="waiting", question={"case": 2, "text": "q", "run_folder": None},
              approvals=[{"kind": "high", "spec_sha256": hashlib.sha256(data).hexdigest(),
                          "spec_bytes": len(data), "time": "T1"}, *extra])
    state.save(cfg, st)
    write(tmp_path, new_text)
    assert run(env, capsys, spec)[0] == 0
    return state.load(cfg, "7")["approvals"]


def test_an_appended_spec_keeps_the_high_approval(env, capsys, tmp_path):
    (a,) = approved_then(env, capsys, tmp_path, GOOD + ANSWERS)
    assert "void" not in a and len(a["kept"]) == 1 and a["kept"][0].endswith("Z")
    assert machine.approved(state.load(env[0], "7"), "high")


def test_a_second_append_and_the_same_spec_keep_it_again(env, capsys, tmp_path):
    approved_then(env, capsys, tmp_path, GOOD + ANSWERS)
    cfg, _ = env
    for text in (GOOD + ANSWERS + "2. B.\n", GOOD + ANSWERS + "2. B.\n"):
        st = state.load(cfg, "7")
        st["status"] = "waiting"
        state.save(cfg, st)
        write(tmp_path, text)
        assert run(env, capsys, tmp_path / "spec.md")[0] == 0
    (a,) = state.load(cfg, "7")["approvals"]
    assert "void" not in a and len(a["kept"]) == 3


@pytest.mark.parametrize("new_text", [GOOD.replace("greeting", "greetinG", 1) + ANSWERS, GOOD[:-1]],
                         ids=["1 changed byte", "1 byte shorter"])
def test_a_changed_or_shorter_spec_voids_the_high_approval(env, capsys, tmp_path, new_text):
    (a,) = approved_then(env, capsys, tmp_path, new_text)
    assert a["void"] and "kept" not in a


def test_merge_live_old_high_and_void_approvals_are_voided_as_before(env, capsys, tmp_path):
    a = approved_then(env, capsys, tmp_path, GOOD + ANSWERS, extra=[
        {"kind": "merge", "head": "b" * 40, "time": "T2"}, {"kind": "live", "head": "b" * 40, "time": "T3"},
        {"kind": "high", "head": "a" * 40, "time": "T4"}])
    assert "void" not in a[0] and all(x["void"] and "kept" not in x for x in a[1:])
    cfg, _ = env
    st = state.load(cfg, "7")
    st.update(status="waiting", approvals=[{**a[0], "void": "T5"}])
    state.save(cfg, st)
    assert run(env, capsys, tmp_path / "spec.md")[0] == 0
    (b,) = state.load(cfg, "7")["approvals"]
    assert b["void"] == "T5" and len(b["kept"]) == 1


# intake.ruling_check runs and stops (fail closed)

def _fake_check(tmp_path, name: str, body: str) -> list[str]:
    script = tmp_path / name
    script.write_text(body, encoding="utf-8")
    return [sys.executable, str(script)]


def _events_file(cfg):
    from wb import events
    return state.home(cfg) / events.FILE


def test_ruling_check_exit_0_goes_on(env, capsys, tmp_path):
    cfg, _ = env
    seen = tmp_path / "seen.txt"
    cfg["intake"]["ruling_check"] = _fake_check(
        tmp_path,
        "ok.py",
        f"import pathlib, sys\npathlib.Path({str(seen)!r}).write_text(sys.argv[-1], encoding='utf-8')\nprint('ok')\n",
    )
    code, out = run(env, capsys, SPEC)
    assert (code, out) == (0, ["WB: INTAKE OK 7"])
    assert seen.read_text(encoding="utf-8") == str(SPEC.resolve())
    assert state.exists(cfg, "7")
    assert tracker.make(cfg).get("7")["state"] == "In Review"
    assert '"kind": "intake"' in _events_file(cfg).read_text(encoding="utf-8")


def test_ruling_check_exit_1_stops_with_its_lines_and_writes_no_state(env, capsys, tmp_path):
    cfg, _ = env
    cfg["intake"]["ruling_check"] = _fake_check(
        tmp_path,
        "conflict.py",
        "import sys\nprint('Q9999 is already taken')\nprint('second detail', file=sys.stderr)\nsys.exit(1)\n",
    )
    code, out = run(env, capsys, SPEC)
    assert code == 1
    assert out == ["Q9999 is already taken", "second detail", "WB: INTAKE REFUSE 7 - 2 problems"]
    assert not state.exists(cfg, "7")
    assert not (tmp_path / "state" / "7" / "tracker.json").exists()
    assert not _events_file(cfg).exists()


def test_ruling_check_exit_1_silent_still_stops(env, capsys, tmp_path):
    cfg, _ = env
    cfg["intake"]["ruling_check"] = _fake_check(tmp_path, "silent.py", "import sys\nsys.exit(1)\n")
    code, out = run(env, capsys, SPEC)
    assert code == 1
    assert out[-1] == "WB: INTAKE REFUSE 7 - 1 problems"
    assert not state.exists(cfg, "7")
    assert not _events_file(cfg).exists()


def test_ruling_check_exit_2_stops(env, capsys, tmp_path):
    cfg, _ = env
    cfg["intake"]["ruling_check"] = _fake_check(
        tmp_path,
        "usage.py",
        "import sys\nprint('plan file missing', file=sys.stderr)\nsys.exit(2)\n",
    )
    code, out = run(env, capsys, SPEC)
    assert code == 1
    assert any("ruling check exited 2" in line for line in out[:-1])
    assert "plan file missing" in out[:-1]
    assert out[-1].startswith("WB: INTAKE REFUSE 7 - ")
    assert not state.exists(cfg, "7")
    assert not (tmp_path / "state" / "7" / "tracker.json").exists()
    assert not _events_file(cfg).exists()


def test_ruling_check_missing_command_stops(env, capsys, tmp_path):
    cfg, _ = env
    cfg["intake"]["ruling_check"] = [str(tmp_path / "no-such-ruling-check")]
    code, out = run(env, capsys, SPEC)
    assert code == 1
    assert out[-1] == "WB: INTAKE REFUSE 7 - 1 problems"
    assert "ruling check" in out[0]
    assert not state.exists(cfg, "7")
    assert not (tmp_path / "state" / "7" / "tracker.json").exists()
    assert not _events_file(cfg).exists()


def test_ruling_check_timeout_stops(env, capsys, tmp_path, monkeypatch):
    from wb import intake
    monkeypatch.setattr(intake, "RULING_CHECK_TIMEOUT", 0.2)
    cfg, _ = env
    cfg["intake"]["ruling_check"] = _fake_check(tmp_path, "slow.py", "import time\ntime.sleep(5)\n")
    code, out = run(env, capsys, SPEC)
    assert code == 1
    assert out[-1] == "WB: INTAKE REFUSE 7 - 1 problems"
    assert "timed out" in out[0]
    assert not state.exists(cfg, "7")
    assert not (tmp_path / "state" / "7" / "tracker.json").exists()
    assert not _events_file(cfg).exists()


def test_ruling_check_runs_only_when_spec_has_no_other_problems(env, capsys, tmp_path):
    cfg, _ = env
    ran = tmp_path / "ran.txt"
    cfg["intake"]["ruling_check"] = _fake_check(
        tmp_path,
        "mark.py",
        f"import pathlib\npathlib.Path({str(ran)!r}).write_text('ran', encoding='utf-8')\n",
    )
    code, out = run(env, capsys, write(tmp_path, BROKEN["a TBD"]))
    assert code == 1
    assert out[-1] == "WB: INTAKE REFUSE 7 - 1 problems"
    assert not ran.exists()
    assert run(env, capsys, SPEC)[0] == 0
    assert ran.read_text(encoding="utf-8") == "ran"


@pytest.mark.parametrize("bad", ["python3", [123], [""], None])
def test_ruling_check_bad_config_is_usage_error(env, capsys, bad):
    cfg, personas = env
    cfg["intake"]["ruling_check"] = bad
    assert main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas) == 2
    assert "intake.ruling_check" in capsys.readouterr().err
    assert not state.exists(cfg, "7")


def test_ruling_check_exit_1_on_amendment_keeps_old_state(env, capsys, tmp_path):
    cfg, _ = env
    cfg["intake"]["ruling_check"] = _fake_check(tmp_path, "ok.py", "pass\n")
    assert run(env, capsys, SPEC)[0] == 0
    st = state.load(cfg, "7")
    st.update(status="waiting", question={"case": 2, "text": "q", "run_folder": None})
    state.save(cfg, st)
    before = (state.item_dir(cfg, "7") / "state.json").read_bytes()
    cfg["intake"]["ruling_check"] = _fake_check(
        tmp_path, "conflict.py", "import sys\nprint('duplicate number')\nsys.exit(1)\n"
    )
    code, out = run(env, capsys, write(tmp_path, GOOD.replace("Small, $40", "Small, $30")))
    assert code == 1
    assert out == ["duplicate number", "WB: INTAKE REFUSE 7 - 1 problems"]
    assert (state.item_dir(cfg, "7") / "state.json").read_bytes() == before


# unset intake.ruling_check prints NOTE on pass only

@pytest.mark.parametrize("mode", ["empty_list", "missing_key", "missing_table"])
def test_no_ruling_check_prints_the_note(env, capsys, tmp_path, mode):
    cfg, personas = env
    if mode == "empty_list":
        cfg["intake"]["ruling_check"] = []
    elif mode == "missing_key":
        cfg["intake"].pop("ruling_check", None)
    else:
        cfg.pop("intake", None)
    code = main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas)
    cap = capsys.readouterr()
    assert code == 0
    assert cap.out.splitlines() == ["NOTE: no ruling check is configured", "WB: INTAKE OK 7"]
    assert cap.err == ""
    assert state.exists(cfg, "7")
    code = main(["intake", str(write(tmp_path, BROKEN["a TBD"])), "--id", "8"], cfg=cfg, personas=personas)
    cap = capsys.readouterr()
    assert code == 1
    assert "NOTE:" not in cap.out and "NOTE:" not in cap.err




# intake loads again and saves under answer.flock


def amend_with(env, capsys, tmp_path, monkeypatch, meanwhile):
    """Intake GOOD, let the item wait, then intake GOOD again with meanwhile() run after the doctor;
    returns (the exit code, the output, the ado.sync calls, the tracker state of the item)."""
    from wb import ado, doctor
    from wb import intake as intake_module

    cfg, _ = env
    spec = write(tmp_path, GOOD)
    assert run(env, capsys, spec)[0] == 0
    st = state.load(cfg, "7")
    st.update(status="waiting", question={"case": 3, "text": "q", "run_folder": None})
    state.save(cfg, st)
    tracker.make(cfg).set_state("7", "Waiting for Owner")
    real = doctor.problems

    def problems(*a, **k):
        meanwhile(cfg)
        return real(*a, **k)

    syncs = []
    monkeypatch.setattr(intake_module.doctor, "problems", problems)
    monkeypatch.setattr(ado, "sync", lambda *a: syncs.append(a[1:]))
    code, out = run(env, capsys, spec)
    return code, out, syncs, tracker.make(cfg).get("7")["state"]


def approve_now(cfg):
    """A save of wb approve <id> high between the first load of intake and its lock."""
    st = state.load(cfg, "7")
    data = open(st["spec"]["path"], "rb").read()
    st["approvals"].append({"kind": "high", "spec_sha256": hashlib.sha256(data).hexdigest(),
                            "spec_bytes": len(data), "url": st["work"]["url"], "time": "T1"})
    st.update(status="running", question=None)
    state.save(cfg, st)


def test_an_intake_refuses_when_the_state_changed_before_its_lock(env, capsys, tmp_path, monkeypatch):
    cfg, _ = env
    saved = []
    code, out, syncs, tr_state = amend_with(env, capsys, tmp_path, monkeypatch,
                                            lambda c: (approve_now(c), saved.append(state.load(c, "7"))))
    assert (code, out) == (1, ["item 7 changed during intake: run wb intake again", "WB: INTAKE REFUSE 7 - 1 problems"])
    st = state.load(cfg, "7")
    assert st == saved[0] and [a.get("void") for a in st["approvals"]] == [None]
    assert (syncs, tr_state) == ([], "Waiting for Owner")


def test_an_intake_refuses_while_a_run_holds_the_lock(env, capsys, tmp_path, monkeypatch):
    from wb import run as wb_run

    cfg, _ = env
    held = []
    try:
        code, out, syncs, tr_state = amend_with(env, capsys, tmp_path, monkeypatch, lambda c: held.append(
            ((state.item_dir(c, "7") / "state.json").read_bytes(), wb_run.take(wb_run.lock_path(c, "7")))))
    finally:
        for _, fd in held:
            wb_run.release(wb_run.lock_path(cfg, "7"), fd)
    assert (code, out) == (1, ["a run is active: run wb intake when it stops", "WB: INTAKE REFUSE 7 - 1 problems"])
    assert (state.item_dir(cfg, "7") / "state.json").read_bytes() == held[0][0]
    assert (syncs, tr_state) == ([], "Waiting for Owner")


def test_an_intake_with_no_overlap_saves_and_syncs_as_before(env, capsys, tmp_path, monkeypatch):
    cfg, _ = env
    code, out, syncs, tr_state = amend_with(env, capsys, tmp_path, monkeypatch, lambda c: None)
    assert (code, out[-1]) == (0, "WB: INTAKE OK 7")
    st = state.load(cfg, "7")
    assert (st["stage"], st["status"], st["question"]) == ("spec-check", "running", None)
    assert (syncs, tr_state) == ([("7", "intake")], "In Review")


def test_an_intake_saves_only_when_it_holds_answer_lock(env, capsys, tmp_path, monkeypatch):
    """A holder of answer.flock (wb approve after its checks) saves first; intake waits for it."""
    import threading

    cfg, _ = env
    at_doctor, saved = threading.Event(), threading.Event()
    real_save = state.save
    spec = write(tmp_path, GOOD)
    assert run(env, capsys, spec)[0] == 0
    st = state.load(cfg, "7")
    st["status"] = "waiting"
    state.save(cfg, st)
    monkeypatch.setattr(state, "save", lambda c, st: (real_save(c, st), saved.set()))
    from wb import doctor

    real = doctor.problems
    monkeypatch.setattr(doctor, "problems", lambda *a, **k: (at_doctor.set(), real(*a, **k))[1])
    got = {}
    t = threading.Thread(target=lambda: got.update(code=main(["intake", str(spec), "--id", "7"], cfg=cfg,
                                                             personas=env[1])))
    with state.answer_lock(cfg, "7"):
        t.start()
        assert at_doctor.wait(4)
        assert not saved.wait(0.5), "intake saved while another process held answer.flock"
    t.join(4)
    assert got["code"] == 0 and saved.is_set()



def test_an_intake_saves_while_it_holds_answer_lock(env, capsys, tmp_path, monkeypatch):
    """The save itself is under answer.flock: no other holder can save between the check and the save."""
    import os

    cfg, _ = env
    spec = write(tmp_path, GOOD)
    assert run(env, capsys, spec)[0] == 0
    st = state.load(cfg, "7")
    st["status"] = "waiting"
    state.save(cfg, st)
    real_save, held = state.save, []

    def save(c, st):
        fd = os.open(state.item_dir(c, "7") / "answer.flock", os.O_RDWR)
        try:
            state.lock_fd(fd, wait=False)
            held.append(False)
        except OSError:
            held.append(True)
        finally:
            os.close(fd)
        real_save(c, st)

    monkeypatch.setattr(state, "save", save)
    assert run(env, capsys, spec)[0] == 0
    assert held == [True]
