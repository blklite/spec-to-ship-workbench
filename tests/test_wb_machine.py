"""wb run-next runs steps until the item waits or is ready;
1 fake-adapter test for each transition, and 1 for the round limit."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import runner_fakes

from runner import UsageError
from wb import ado, events, machine, state, third, tracker
from wb.cli import main
from wb_fakes import GOOD_SPEC_TEXT, HEAD, make_cfg, start

GO = "Notes.\n\nSPEC-CHECK 7: GO"
QUESTIONS = "Notes.\n\nSPEC-CHECK 7: QUESTIONS - 2 questions"
READY = "Built.\n\nBUILD: READY " + HEAD
CLOSE = "Review.\n\nREVIEW: CLOSE"
REWORK = ("Review.\n\n[Critical] Certain a.py:1 - data loss (blocking)\n"
          "[High] Likely b.py:2 - a wrong field (blocking)\n\nREVIEW: REWORK - 2 blocking")
CR_CLEAN = "No findings.\n\nCODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"
DONE = "Repaired.\n\nREWORK: DONE"


@pytest.fixture
def item(tmp_path, monkeypatch):
    return start(tmp_path, monkeypatch)


def run(item):
    cfg, personas, _ = item
    return machine.run_next(cfg, personas, "7")


def happy(r):
    """The good reply for each role whose queue a test did not fill."""
    for role, text in (("spec-checker", GO), ("builder", READY), ("reviewer", CLOSE), ("second-reviewer", CR_CLEAN)):
        if not r.queues[role]:
            r.add(role, text)
    return r


def test_go_build_ready_review_close_is_ready(item):
    cfg, personas, r = item
    st = run((cfg, personas, happy(r)))
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    assert r.roles() == ["spec-checker", "builder", "second-reviewer", "reviewer"]
    assert [s["runner"] for s in st["steps"]] == [f"fake-{x}" for x in r.roles()]  # from the role map
    assert [s["status"] for s in st["steps"]] == ["OK"] * 4
    assert st["rounds_used"] == 0 and st["not_verified"] == []
    assert state.load(cfg, "7") == st


def test_spec_check_questions_waits(item):
    cfg, _, r = item
    r.add("spec-checker", QUESTIONS).add("builder", READY)
    st = run(item)
    assert (st["stage"], st["status"]) == ("spec-check", "waiting")
    assert st["question"]["case"] == 2 and st["question"]["spec_questions"]
    assert r.roles() == ["spec-checker"]
    assert tracker.make(cfg).get("7")["state"] == "Waiting for Owner"


def test_build_blocked_waits(item):
    _, _, r = item
    r.add("spec-checker", GO).add("builder", "BUILD: BLOCKED - the spec names a missing file")
    st = run(item)
    assert (st["stage"], st["status"], st["question"]["case"]) == ("build", "waiting", 2)
    assert "the spec names a missing file" in st["question"]["text"]
    assert r.roles() == ["spec-checker", "builder"]


def test_review_rework_goes_to_rework_and_done_counts_1_round(item):
    _, _, r = item
    happy(r.add("reviewer", REWORK, CLOSE).add("rework", DONE))
    st = run(item)
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    assert r.roles() == ["spec-checker", "builder", "second-reviewer", "reviewer", "rework",
                         "second-reviewer", "reviewer"]
    assert st["rounds_used"] == 1


def test_rework_then_run_next_runs_1_round(item, tmp_path, capsys):
    """after `wb rework`, run-next runs the rework step with the new answer, then the review."""
    cfg, personas, r = item
    assert run((cfg, personas, happy(r)))["status"] == "ready"
    answer = tmp_path / "findings.md"
    answer.write_text("Repair the Medium finding.\n", encoding="utf-8")
    assert main(["rework", "7", "--file", str(answer), "--by", "main"], cfg=cfg, personas=personas) == 0
    happy(r.add("rework", DONE))
    st = run(item)
    assert r.roles()[4:] == ["rework", "second-reviewer", "reviewer"]
    stored = state.item_dir(cfg, "7") / "answers" / "001.md"
    assert st["answers"] == [str(stored)]
    prompt = (Path(st["steps"][4]["run_folder"]) / "prompt.md").read_text(encoding="utf-8")
    assert f"\n- Owner answer: {stored}\n" in prompt
    assert (st["stage"], st["status"], st["rounds_used"]) == ("delivery", "ready", 1)


def test_second_review_high_findings_are_blocking(item):
    """a High of the second review blocks when the reviewer verifies it as a graded blocking line."""
    _, _, r = item
    r.add("second-reviewer", "CODE-REVIEW: 3 findings (0 critical, 1 high, 2 medium, 0 low)", CR_CLEAN)
    r.add("reviewer", "1. Certain [High] a.py:1 - the field is wrong\n2. Likely [Medium] b.py:2 - x\n"
                      "3. Likely [Medium] c.py:3 - y\n[High] Certain a.py:1 - a wrong field (blocking)\n"
                      "SECOND-REVIEW: 3 findings (1 certain, 2 likely, 0 unlikely, 0 contrived, 0 not verified)\n"
                      "REVIEW: REWORK - 1 blocking", CLOSE)
    happy(r.add("rework", DONE))
    st = run(item)
    assert st["status"] == "ready"
    assert r.roles()[4:] == ["rework", "second-reviewer", "reviewer"]


def test_second_review_medium_and_low_findings_do_not_block(item):
    _, _, r = item
    r.add("second-reviewer", "CODE-REVIEW: 3 findings (0 critical, 0 high, 2 medium, 1 low)")
    r.add("reviewer", "1. Likely [Medium] a.py:1 - x\n2. Likely [Medium] b.py:2 - y\n3. Certain [Low] c.py:3 - z\n"
                      "SECOND-REVIEW: 3 findings (1 certain, 2 likely, 0 unlikely, 0 contrived, 0 not verified)\n"
                      "REVIEW: CLOSE")
    st = run((*item[:2], happy(r)))
    assert st["status"] == "ready" and "rework" not in r.roles() and r.roles()[-1] == "reviewer"


def test_rework_blocked_waits(item):
    _, _, r = item
    happy(r.add("reviewer", REWORK).add("rework", "REWORK: BLOCKED - a test must change"))
    st = run(item)
    assert (st["stage"], st["status"], st["question"]["case"]) == ("rework", "waiting", 2)
    assert st["rounds_used"] == 0


def test_the_round_limit_waits_with_case_4(item):
    _, _, r = item
    happy(r.add("reviewer", REWORK).add("rework", DONE))
    st = run(item)
    assert st["limits"]["rounds"] == 2
    assert r.roles() == ["spec-checker", "builder"] + ["second-reviewer", "reviewer", "rework"] * 2 + [
        "second-reviewer", "reviewer"]
    assert (st["stage"], st["status"], st["question"]["case"], st["rounds_used"]) == ("rework", "waiting", 4, 2)


def test_a_step_that_is_not_ok_runs_once_more(item):
    _, _, r = item
    happy(r.add("builder", "no last line", READY))
    st = run(item)
    assert st["status"] == "ready"
    assert [s["status"] for s in st["steps"]][:3] == ["OK", "INVALID", "OK"]


def test_a_step_that_fails_twice_waits_with_its_reason(item):
    _, _, r = item
    happy(r.add("builder", "no last line", "still none", READY))
    st = run(item)
    assert (st["stage"], st["status"], st["question"]["case"]) == ("build", "waiting", 2)
    assert "INVALID twice" in st["question"]["text"] and "still none" in st["question"]["text"]
    assert r.roles() == ["spec-checker", "builder", "builder"]
    assert st["retried"] is False


def test_a_last_line_of_another_item_is_not_ok(item):
    _, _, r = item
    r.add("spec-checker", "SPEC-CHECK 8: GO")
    st = run(item)
    assert st["status"] == "waiting" and r.roles() == ["spec-checker", "spec-checker"]
    assert "does not fit item 7" in st["question"]["text"]


def test_rework_with_0_blocking_is_not_a_pass(item):
    _, _, r = item
    happy(r.add("reviewer", "REVIEW: REWORK - 0 blocking"))
    st = run(item)
    assert st["status"] == "waiting" and r.roles()[2:] == ["second-reviewer", "reviewer", "reviewer"]


def test_second_reviewer_unavailable_is_not_verified_and_does_not_stop(item):
    cfg, _, r = item
    cfg["runners"]["fake-second-reviewer"]["command"] = "no-such-cli-for-the-workbench"
    st = run((cfg, item[1], happy(r)))
    assert st["status"] == "ready"
    assert r.roles() == ["spec-checker", "builder", "second-reviewer", "reviewer"]  # no second try
    assert st["steps"][2]["status"] == "UNAVAILABLE" and st["steps"][2]["outcome"] is None
    assert len(st["not_verified"]) == 1 and "second review did not run" in st["not_verified"][0]


def test_second_reviewer_unavailable_keeps_the_reviewer_findings(item):
    cfg, _, r = item
    cfg["runners"]["fake-second-reviewer"]["command"] = "no-such-cli-for-the-workbench"
    happy(r.add("reviewer", REWORK, CLOSE).add("rework", DONE))
    st = run(item)
    assert st["status"] == "ready" and st["rounds_used"] == 1
    assert len(st["not_verified"]) == 2


def test_low_tier_has_no_second_review(tmp_path, monkeypatch):
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=GOOD_SPEC_TEXT.replace(
        "**Tier:** Medium", "**Tier:** Low"))
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "ready" and "second-reviewer" not in r.roles()


def test_head_before_and_after_are_recorded(item):
    cfg, _, r = item
    head = machine.head(cfg["work"]["home"] + "/7")
    st = run((cfg, item[1], happy(r)))
    assert len(head) == 40
    assert all((s["head_before"], s["head_after"]) == (head, head) for s in st["steps"])


def test_a_waiting_or_ready_item_runs_no_step(item):
    _, _, r = item
    happy(r)
    run(item)
    n = len(r.calls)
    assert run(item)["status"] == "ready" and len(r.calls) == n


def test_the_work_folder_must_be_a_git_work_tree(tmp_path):
    from wb import intake
    from wb_fakes import SPEC

    cfg, personas = make_cfg(tmp_path)
    assert intake.intake(cfg, str(SPEC), "7") == []
    with pytest.raises(UsageError, match="git work tree"):
        machine.run_next(cfg, personas, "7")
    (tmp_path / "work" / "7").mkdir(parents=True)  # a plain folder inside no work tree of its own
    with pytest.raises(UsageError, match="git work tree"):
        machine.run_next(cfg, personas, "7")


def test_cli_run_next_prints_the_result(item, capsys):
    cfg, personas, r = item
    r.add("spec-checker", QUESTIONS)
    assert main(["run-next", "7", "--foreground"], cfg=cfg, personas=personas) == 0
    assert capsys.readouterr().out.splitlines()[-1].startswith("WB: WAITING 7 - case 2: The spec check asks")
    st = state.load(cfg, "7")
    st.update(status="ready", stage="delivery")
    state.save(cfg, st)
    assert main(["run-next", "7", "--foreground"], cfg=cfg, personas=personas) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "WB: READY 7"


# --- the runner deletes the review token of a step that the wrapper could not end ---

class Died(Exception):
    """The host dies in the middle of a step."""


posix = pytest.mark.skipif(os.name != "posix", reason="a symlink can need a privilege on Windows")
no_bits = pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="Windows and root ignore the mode of a folder")
TOKEN_CASES = ["file", "no file", "folder, no file", "token folder", pytest.param("workbench link", marks=posix),
               pytest.param("config link", marks=posix), pytest.param("no bits", marks=no_bits),
               pytest.param("home no bits", marks=no_bits), pytest.param("home link", marks=posix),
               pytest.param("token link", marks=posix)]


def put_token(st: dict, case: str, victim: Path) -> Path:
    """What a step leaves in its home: the review token file, nothing, its folders with no file (the wrapper
    deleted it), a folder at the path of the file, a symlink to a folder outside the step home that holds a
    review-token, the file in folders with no bits, a step home that is a symlink to an outside home with the
    file, or a review-token that is a symlink to an outside folder. Returns the path of the file."""
    config = machine.step_dir(st) / "home" / ".config"
    rf = config / "workbench" / "review-token"
    if case in ("file", "no bits", "home no bits"):
        rf.parent.mkdir(parents=True, exist_ok=True)
        rf.write_text("x\n", encoding="utf-8")
    if case == "folder, no file":
        rf.parent.mkdir(parents=True, exist_ok=True)
    elif case == "token folder":
        rf.mkdir(parents=True)
    elif case == "no bits":  # a step that takes the bits of its folders away
        rf.parent.chmod(0o500)
        config.chmod(0)
    elif case == "home no bits":  # chmod 000 "$HOME"
        config.parent.chmod(0)
    elif case == "workbench link":
        config.mkdir(parents=True, exist_ok=True)
        os.symlink(victim, rf.parent)
    elif case == "config link":
        os.symlink(victim.parent, config)
    elif case == "home link":
        outside = outside_home(victim) / ".config" / "workbench"
        outside.mkdir(parents=True, exist_ok=True)
        (outside / "review-token").write_text("keep\n", encoding="utf-8")
        shutil.rmtree(config.parent)  # run_one made the step home
        os.symlink(outside_home(victim), config.parent)
    elif case == "token link":
        rf.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(victim, rf)
    return rf


def outside_home(victim: Path) -> Path:
    return victim.parent / "home"


def victim_of(tmp_path: Path) -> Path:
    victim = tmp_path / "outside" / "workbench"
    victim.mkdir(parents=True)
    (victim / "review-token").write_text("keep\n", encoding="utf-8")
    return victim


def check_token(case: str, rf: Path, victim: Path) -> None:
    if case in ("file", "no file", "folder, no file", "no bits", "home no bits"):
        assert not rf.exists()
    elif case == "token folder":  # left for the next step, which deletes its whole step folder
        assert rf.is_dir()
    elif case == "home link":
        rf = outside_home(victim) / ".config" / "workbench" / "review-token"
        assert rf.read_text(encoding="utf-8") == "keep\n"
    elif case == "token link":  # the link goes, and its target stays
        assert not rf.is_symlink() and not rf.exists()
        assert (victim / "review-token").read_text(encoding="utf-8") == "keep\n"
    else:  # the delete follows no symlink
        assert (victim / "review-token").read_text(encoding="utf-8") == "keep\n"


LINKS = {"home link": ("home",), "config link": ("home", ".config"), "workbench link": ("home", ".config", "workbench")}


def check_link_noted(st: dict, case: str, steps: list[int]) -> None:
    """A link case: 1 line for each step that names the linked folder and no token value. Other cases: none."""
    lines = [x for x in st["not_verified"] if ": the review token was not deleted: " in x]
    assert len(lines) == (len(steps) if case in LINKS else 0), st["not_verified"]
    for n, line in zip(steps, lines):
        folder = machine.step_dir(st).joinpath(*LINKS[case])
        assert line.startswith(f"step {n}: ") and f"{folder} is a symlink" in line and "keep" not in line, line


def wrapped(cfg: dict, monkeypatch, tmp_path: Path) -> None:
    cfg["runners"]["fake-builder"]["wrap"] = [runner_fakes.install_wrap(monkeypatch, tmp_path)]


@pytest.mark.parametrize("case", TOKEN_CASES)
def test_the_runner_deletes_the_review_token_after_a_timeout(item, tmp_path, monkeypatch, case):
    """A timeout kills the wrapper, which then cannot delete the file."""
    cfg, personas, r = item
    wrapped(cfg, monkeypatch, tmp_path)
    victim = victim_of(tmp_path)
    inner, files = machine.run_step, []

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        c = inner(folder, prompt, timeout, runner, out, cfg=cfg)
        if runner != "fake-builder":
            return c
        files.append(put_token(state.load(cfg, "7"), case, victim))
        return {**c, "status": "TIMEOUT", "reason": "stopped at the time limit"}

    monkeypatch.setattr(machine, "run_step", step)
    st = run((cfg, personas, r.add("spec-checker", GO).add("builder", READY).add("builder", READY)))
    assert [(s["role"], s["status"]) for s in st["steps"]] == [("spec-checker", "OK"), ("builder", "TIMEOUT"),
                                                               ("builder", "TIMEOUT")]
    check_token(case, files[-1], victim)
    check_link_noted(st, case, [2, 3])


@pytest.mark.parametrize("case", TOKEN_CASES)
def test_the_runner_deletes_the_review_token_of_an_interrupted_step(item, tmp_path, monkeypatch, case):
    """A reboot kills the wrapper: run-next ends the open step and deletes the file."""
    cfg, personas, r = item
    wrapped(cfg, monkeypatch, tmp_path)
    victim = victim_of(tmp_path)
    inner = machine.run_step

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        if runner != "fake-builder":
            return inner(folder, prompt, timeout, runner, out, cfg=cfg)
        raise Died()

    monkeypatch.setattr(machine, "run_step", step)
    with pytest.raises(Died):
        run((cfg, personas, r.add("spec-checker", GO)))
    st = state.load(cfg, "7")
    assert st["open_step"]["role"] == "builder"
    rf = put_token(st, case, victim)  # after the death: a reboot runs no finally of run_one
    machine.recover(cfg, tracker.make(cfg), st)
    assert st["open_step"] is None and st["steps"][-1]["reason"] == "interrupted"
    check_token(case, rf, victim)
    check_link_noted(state.load(cfg, "7"), case, [2])


def test_a_refused_recovery_still_deletes_the_review_token(item, tmp_path, monkeypatch):
    """The file goes before the checks of the work folder, which can stop run-next."""
    cfg, personas, r = item
    st = state.load(cfg, "7")
    st["open_step"] = {"n": 1, "stage": "spec-check", "role": "spec-checker", "runner": "fake-spec-checker",
                       "run_folder": str(tmp_path / "run"), "head_before": HEAD, "start": "x"}
    rf = put_token(st, "file", tmp_path)
    monkeypatch.setattr(machine.guard, "check_git", lambda folder: "an unsafe .git")
    with pytest.raises(UsageError):
        machine.recover(cfg, tracker.make(cfg), st)
    assert not rf.exists()


# --- a step that locks its folders cannot stop a run ---

def old_home(item, tmp_path, monkeypatch) -> Path:
    """The step home that an earlier wrapped step left, before the next wrapped step."""
    cfg, personas, r = item
    wrapped(cfg, monkeypatch, tmp_path)
    home = machine.step_dir(state.load(cfg, "7")) / "home"
    home.mkdir(parents=True)
    return home


def next_step(item) -> dict:
    cfg, personas, r = item
    st = run((cfg, personas, r.add("spec-checker", GO).add("builder", "BUILD: BLOCKED - stop here")))
    assert [s["role"] for s in st["steps"]] == ["spec-checker", "builder"]
    return st


@no_bits
def test_a_mode_0_folder_two_levels_below_the_step_home_does_not_stop_the_next_step(item, tmp_path, monkeypatch):
    home = old_home(item, tmp_path, monkeypatch)
    locked = home / "a" / "b"
    (locked / "c").mkdir(parents=True)
    (locked / "c" / "f.txt").write_text("x", encoding="utf-8")
    locked.chmod(0)
    next_step(item)
    assert list(home.iterdir()) == []


@no_bits
def test_deep_locked_folders_and_folders_with_no_x_bit_do_not_stop_the_next_step(item, tmp_path, monkeypatch):
    """400 nested folders of mode 0 (a recursion in the callback hit the limit), and folders of mode 400."""
    home = old_home(item, tmp_path, monkeypatch)
    chain = [home / "deep"]
    for _ in range(399):
        chain.append(chain[-1] / "d")
    chain[-1].mkdir(parents=True)
    for name in ("no-x", "no-x-with-a-folder"):
        (home / name / "sub").mkdir(parents=True)
    (home / "no-x" / "sub").rmdir()
    for folder in [*reversed(chain), home / "no-x", home / "no-x-with-a-folder"]:
        folder.chmod(0 if folder in chain else 0o400)
    next_step(item)
    assert list(home.iterdir()) == []


@no_bits
def test_the_step_folder_delete_follows_no_symlink(item, tmp_path, monkeypatch):
    """Links in a folder of mode 500 and in a folder of mode 0, so that the delete of each link needs the fix."""
    home = old_home(item, tmp_path, monkeypatch)
    targets = {}
    for mode in (0o700, 0o500):
        t = tmp_path / f"outside-{mode:o}"
        t.mkdir()
        (t / "keep.txt").write_text("keep\n", encoding="utf-8")
        t.chmod(mode)
        targets[t] = mode
    for name, mode in (("read-only", 0o500), ("no-bits", 0)):
        folder = home / name
        folder.mkdir()
        for t in targets:
            os.symlink(t, folder / t.name)
        folder.chmod(mode)
    next_step(item)
    assert list(home.iterdir()) == []
    for t, mode in targets.items():
        assert (t.stat().st_mode & 0o777, (t / "keep.txt").read_text(encoding="utf-8")) == (mode, "keep\n")


@no_bits
def test_a_locked_folder_deeper_than_path_max_does_not_stop_the_next_step(item, tmp_path, monkeypatch):
    """20 levels of 250 characters: the full path is longer than PATH_MAX, so the tree is made with dir_fd."""
    home = old_home(item, tmp_path, monkeypatch)
    target = tmp_path / "outside"
    target.mkdir()
    target.chmod(0o700)
    fds = [os.open(home, os.O_RDONLY | os.O_DIRECTORY)]
    try:
        for _ in range(20):
            os.mkdir("d" * 250, dir_fd=fds[-1])
            fds.append(os.open("d" * 250, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fds[-1]))
        os.mkdir("locked", dir_fd=fds[-1])
        os.symlink(target, "link", dir_fd=fds[-1])
        os.chmod("locked", 0, dir_fd=fds[-1])
    finally:
        for fd in fds:
            os.close(fd)
    next_step(item)
    assert list(home.iterdir()) == [] and target.stat().st_mode & 0o777 == 0o700


def test_a_step_folder_that_stays_stops_the_step_with_its_path(item, tmp_path, monkeypatch):
    cfg, personas, r = item
    home = old_home(item, tmp_path, monkeypatch)
    monkeypatch.setattr(machine.shutil, "rmtree", lambda *a, **k: None)
    monkeypatch.setattr(machine.subprocess, "run",
                        lambda args, **k: subprocess.CompletedProcess(args, 1, "", "Permission denied"))
    with pytest.raises(UsageError) as e:
        machine.clear_step_dir(home.parent)
    assert str(home.parent) in str(e.value)
    if os.name == "posix":  # the stderr of chmod and rm: the stub of rmtree on Windows gives no text
        assert "Permission denied" in str(e.value)


def test_an_oserror_of_the_non_posix_delete_gives_the_usual_error(tmp_path, monkeypatch):
    folder = tmp_path / "x.step"
    folder.mkdir()

    def refused(path, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(machine.shutil, "rmtree", refused)
    with pytest.raises(UsageError) as e, monkeypatch.context() as m:
        m.setattr(machine.os, "name", "nt")
        machine.clear_step_dir(folder)
    assert f"cannot delete the step folder {folder}." in str(e.value) and "[Errno 13] Permission denied" in str(e.value)


@posix
@pytest.mark.parametrize("tool", ["chmod", "rm"])
def test_a_missing_tool_of_the_delete_gives_the_usual_error(tmp_path, monkeypatch, tool):
    """No chmod: rm still deletes the folder, and nothing is raised. No rm: the folder stays."""
    folder = tmp_path / "x.step"
    (folder / "home").mkdir(parents=True)
    inner = subprocess.run

    def run(args, **kwargs):
        if args[0] == tool:
            raise FileNotFoundError(2, "No such file or directory", tool)
        return inner(args, **kwargs)

    monkeypatch.setattr(machine.subprocess, "run", run)
    if tool == "chmod":
        machine.clear_step_dir(folder)
        assert not os.path.lexists(folder)
        return
    with pytest.raises(UsageError) as e:
        machine.clear_step_dir(folder)
    assert f"cannot delete the step folder {folder}." in str(e.value)
    assert "[Errno 2] No such file or directory: 'rm'" in str(e.value)



@no_bits
def test_the_callback_of_the_delete_does_not_chmod_through_a_symlink(tmp_path):
    """A link to a folder that rmtree could not delete goes, and its target keeps its mode."""
    target = tmp_path / "outside"
    target.mkdir()
    target.chmod(0o500)
    os.symlink(target, tmp_path / "link")
    machine._writable(os.unlink, str(tmp_path / "link"), None)
    assert not (tmp_path / "link").is_symlink() and target.stat().st_mode & 0o777 == 0o500


@no_bits
def test_the_callback_removes_a_locked_folder_and_follows_no_link(tmp_path):
    """A mode 0 folder that holds a file, a nested mode 0 folder with a file, and a link to an outside folder
    of mode 500. The callback removes a folder whatever the function that failed on it, here os.open."""
    target = tmp_path / "outside"
    target.mkdir()
    (target / "keep.txt").write_text("keep\n", encoding="utf-8")
    target.chmod(0o500)
    locked = tmp_path / "locked"
    (locked / "nested").mkdir(parents=True)
    (locked / "f.txt").write_text("x", encoding="utf-8")
    (locked / "nested" / "f.txt").write_text("x", encoding="utf-8")
    os.symlink(target, locked / "link")
    (locked / "nested").chmod(0)
    locked.chmod(0)
    machine._writable(os.open, str(locked), None)
    assert not os.path.lexists(locked)
    assert (target.stat().st_mode & 0o777, (target / "keep.txt").read_text(encoding="utf-8")) == (0o500, "keep\n")


def test_the_callback_returns_when_the_path_is_gone(tmp_path):
    """The outer rmtree can call os.rmdir on a folder that the callback already removed."""
    machine._writable(os.rmdir, str(tmp_path / "gone"), None)


def refuse_token_delete(monkeypatch, st: dict, how: str) -> str:
    """A review token file with a value made at run time, and a Path.unlink or Path.chmod that raises
    PermissionError in the step folder; returns the value."""
    value = "wbreview" + os.urandom(8).hex()
    rf = put_token(st, "file", Path())
    rf.write_text(value + "\n", encoding="utf-8")
    inner, root = getattr(Path, how), machine.step_dir(st)

    def refused(self, *args, **kwargs):
        if self == root or root in self.parents:
            raise PermissionError(13, "Permission denied", str(self))
        return inner(self, *args, **kwargs)

    monkeypatch.setattr(Path, how, refused)
    return value


def check_noted(cfg: dict, n: int, value: str) -> dict:
    """The saved state: no open step, and 1 line for step n that names no token value."""
    st = state.load(cfg, "7")
    lines = [x for x in st["not_verified"] if x.startswith(f"step {n}: the review token was not deleted: ")]
    assert st["open_step"] is None and len(lines) == 1, st["not_verified"]
    assert all(value not in x for x in st["not_verified"])
    return st


@pytest.mark.parametrize("how", ["unlink", "chmod"])
def test_a_refused_token_delete_after_a_step_is_noted_and_the_step_is_recorded(item, tmp_path, monkeypatch, how):
    cfg, personas, r = item
    wrapped(cfg, monkeypatch, tmp_path)
    inner, values = machine.run_step, []

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        c = inner(folder, prompt, timeout, runner, out, cfg=cfg)
        if runner == "fake-builder":
            values.append(refuse_token_delete(monkeypatch, state.load(cfg, "7"), how))
        return c

    monkeypatch.setattr(machine, "run_step", step)
    st = run((cfg, personas, r.add("spec-checker", GO).add("builder", "BUILD: BLOCKED - stop here")))
    assert [(s["role"], s["status"]) for s in st["steps"]] == [("spec-checker", "OK"), ("builder", "OK")]
    assert check_noted(cfg, 2, values[0])["steps"][-1]["outcome"] == st["steps"][-1]["outcome"]


@pytest.mark.parametrize("how", ["unlink", "chmod"])
def test_a_refused_token_delete_in_the_recovery_is_noted_and_the_step_ends(item, tmp_path, monkeypatch, how):
    cfg, personas, r = item
    wrapped(cfg, monkeypatch, tmp_path)
    inner = machine.run_step

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        if runner != "fake-builder":
            return inner(folder, prompt, timeout, runner, out, cfg=cfg)
        raise Died()

    monkeypatch.setattr(machine, "run_step", step)
    with pytest.raises(Died):
        run((cfg, personas, r.add("spec-checker", GO)))
    st = state.load(cfg, "7")
    value = refuse_token_delete(monkeypatch, st, how)
    machine.recover(cfg, tracker.make(cfg), st)
    assert check_noted(cfg, 2, value)["steps"][-1]["reason"] == "interrupted"


@pytest.mark.parametrize("how", ["unlink", "chmod"])
def test_a_refused_token_delete_keeps_the_usage_error_of_the_step(item, tmp_path, monkeypatch, how):
    cfg, personas, r = item
    wrapped(cfg, monkeypatch, tmp_path)
    inner, values = machine.run_step, []

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        if runner != "fake-builder":
            return inner(folder, prompt, timeout, runner, out, cfg=cfg)
        values.append(refuse_token_delete(monkeypatch, state.load(cfg, "7"), how))
        raise UsageError("the runner did not start")

    monkeypatch.setattr(machine, "run_step", step)
    with pytest.raises(UsageError, match="the runner did not start"):
        run((cfg, personas, r.add("spec-checker", GO)))
    check_noted(cfg, 2, values[0])


def test_a_refused_token_delete_in_a_refused_recovery_is_saved_once(item, tmp_path, monkeypatch):
    """The check of the work folder stops run-next after the note: the saved state holds the line, 1 time
    after 2 run-nexts."""
    cfg, personas, r = item
    st = state.load(cfg, "7")
    st["open_step"] = {"n": 1, "stage": "spec-check", "role": "spec-checker", "runner": "fake-spec-checker",
                       "run_folder": str(tmp_path / "run"), "head_before": HEAD, "start": "x"}
    state.save(cfg, st)
    value = refuse_token_delete(monkeypatch, st, "unlink")
    monkeypatch.setattr(machine.guard, "check_git", lambda folder: "an unsafe .git")
    for _ in range(2):
        with pytest.raises(UsageError):
            machine.recover(cfg, tracker.make(cfg), state.load(cfg, "7"))
    lines = [x for x in state.load(cfg, "7")["not_verified"] if value not in x
             and x.startswith("step 1: the review token was not deleted: ")]
    assert len(lines) == 1, state.load(cfg, "7")["not_verified"]


def test_the_note_of_a_refused_token_delete_is_added_once(item, monkeypatch):
    cfg, personas, r = item
    st = state.load(cfg, "7")
    refuse_token_delete(monkeypatch, st, "chmod")
    machine.note_review_token(st, 3)
    machine.note_review_token(st, 3)
    assert len([x for x in st["not_verified"] if x.startswith("step 3: the review token")]) == 1, st["not_verified"]


# --- the builder trial is open, full or stopped ---

def trial_setup(tmp_path, cap=10):
    """A config whose builder has the small runner fake-small, and a cap of cap items (None: no cap)."""
    from wb_fakes import make_cfg

    cfg, personas = make_cfg(tmp_path)
    cfg["runners"]["fake-small"] = dict(cfg["runners"]["fake-builder"])
    personas["roles"]["builder"]["small_runner"] = "fake-small"
    if cap is not None:
        personas["roles"]["builder"]["small_runner_items"] = cap
    return cfg, personas


def put(cfg, item_id, runner="fake-small", rounds=0, limit=2, size="Small", tier="Low", running=False, **fields):
    """A state with 1 builder step on runner (None: no build yet); running: the build is the open step."""
    st = state.new(item_id)
    st.update(size=size, tier=tier, stage="build", rounds_used=rounds,
              limits={"usd": 40.0, "hours": 2.0, "rounds": limit}, **fields)
    if runner is not None:
        step = {"n": 1, "stage": "build", "role": "builder", "runner": runner, "run_folder": "x"}
        st.update(open_step=step) if running else st["steps"].append(step)
    state.save(cfg, st)
    return st


def test_trial_is_open_with_9_other_items_and_full_with_10(tmp_path):
    cfg, personas = trial_setup(tmp_path)
    for k in range(9):
        put(cfg, f"t{k}")
    put(cfg, "o1", runner="fake-builder")  # built on the role runner: not a trial item
    put(cfg, "new", runner=None)
    assert machine.trial(cfg, personas, "new") == "open"
    put(cfg, "t9", running=True)  # a running build counts
    assert machine.trial(cfg, personas, "new") == "full"


def test_trial_does_not_count_this_item(tmp_path):
    cfg, personas = trial_setup(tmp_path)
    for k in range(10):
        put(cfg, f"t{k}")
    assert machine.trial(cfg, personas, "t0") == "open"
    assert machine.trial(cfg, personas, "other") == "full"


def test_trial_stops_at_4_rework_rounds_over_its_items(tmp_path):
    cfg, personas = trial_setup(tmp_path)
    put(cfg, "t1", rounds=1, limit=5)
    put(cfg, "t2", rounds=1, limit=5)
    put(cfg, "t3", rounds=1, limit=5)
    put(cfg, "o1", runner="fake-builder", rounds=3, limit=5)  # not a trial item
    assert machine.trial(cfg, personas, "new") == "open"
    put(cfg, "t3", rounds=2, limit=5)
    assert machine.trial(cfg, personas, "new") == "stopped"
    assert machine.trial(cfg, personas, "t3") == "stopped"  # this item counts in the stop


def test_trial_stops_when_1_item_uses_all_its_rework_rounds(tmp_path):
    cfg, personas = trial_setup(tmp_path)
    put(cfg, "t1", rounds=0, limit=0)  # a limit of 0 never stops the trial
    put(cfg, "t2", rounds=1, limit=2)
    assert machine.trial(cfg, personas, "new") == "open"
    put(cfg, "t2", rounds=2, limit=2)
    assert machine.trial(cfg, personas, "new") == "stopped"


def test_trial_full_and_stopped_is_stopped(tmp_path):
    cfg, personas = trial_setup(tmp_path, cap=2)
    put(cfg, "t1", rounds=2, limit=2)
    put(cfg, "t2")
    assert machine.trial(cfg, personas, "new") == "stopped"


def test_trial_with_no_cap_is_always_open(tmp_path):
    cfg, personas = trial_setup(tmp_path, cap=None)
    for k in range(3):
        put(cfg, f"t{k}", rounds=2, limit=2)
    assert machine.trial(cfg, personas, "new") == "open"


def test_trial_skips_an_unreadable_state(tmp_path):
    cfg, personas = trial_setup(tmp_path, cap=1)
    (state.home(cfg) / "bad").mkdir(parents=True)
    (state.home(cfg) / "bad" / "state.json").write_text("{not json", encoding="utf-8")
    (state.home(cfg) / "empty").mkdir()
    assert machine.trial(cfg, personas, "new") == "open"
    put(cfg, "t1")
    assert machine.trial(cfg, personas, "new") == "full"


def test_trial_stop_names_its_rule(tmp_path):
    cfg, personas = trial_setup(tmp_path)
    assert machine.trial_stop([put(cfg, "t1", rounds=2, limit=2)]) == "item t1 used all its rework rounds"
    assert machine.trial_stop([put(cfg, f"t{k}", rounds=1, limit=5) for k in range(4)]) == (
        "4 or more rework rounds over the trial items")
    assert machine.trial_stop([]) is None


# --- the builder step of a Small item of a trial tier goes to small_runner ---

def small_item(tmp_path, monkeypatch, tier="Low", size="Small"):
    """An item after intake whose builder has the small runner fake-small (the builder's reply script); the steps
    of fake-small take the replies of the builder."""
    text = (GOOD_SPEC_TEXT.replace("**Tier:** Medium", f"**Tier:** {tier}")
            .replace("**Size:** Small", f"**Size:** {size}"))
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=text)
    cfg["runners"]["fake-small"] = dict(cfg["runners"]["fake-builder"])
    personas["roles"]["builder"].update(small_runner="fake-small", small_runner_items=10)
    step = machine.run_step
    monkeypatch.setattr(machine, "run_step", lambda folder, prompt, timeout, runner, out, *, cfg=None: step(
        folder, prompt, timeout, "fake-builder" if runner == "fake-small" else runner, out, cfg=cfg))
    return cfg, personas, r


@pytest.mark.parametrize("tier", ["Low", "Medium"])
def test_small_builder_a_small_item_of_a_trial_tier_builds_on_the_small_runner(tmp_path, monkeypatch, tier):
    cfg, personas, r = small_item(tmp_path, monkeypatch, tier)
    st = run((cfg, personas, happy(r)))
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    assert [(s["role"], s["runner"]) for s in st["steps"]] == [
        ("spec-checker", "fake-spec-checker"), ("builder", "fake-small"),
        *([("second-reviewer", "fake-second-reviewer")] if tier == "Medium" else []), ("reviewer", "fake-reviewer")]


def test_small_builder_a_medium_size_item_builds_on_the_role_runner(tmp_path, monkeypatch):
    cfg, personas, r = small_item(tmp_path, monkeypatch, size="Medium")
    st = run((cfg, personas, happy(r)))
    assert [s["runner"] for s in st["steps"] if s["role"] == "builder"] == ["fake-builder"]


def test_small_builder_only_the_builder_of_a_small_trial_tier_item(tmp_path):
    cfg, personas = trial_setup(tmp_path)
    st = put(cfg, "7", runner=None)
    assert machine.builder_runner(cfg, personas, st, "builder") == "fake-small"
    for role in ("rework", "reviewer", "second-reviewer", "spec-checker"):
        assert machine.builder_runner(cfg, personas, st, role) == f"fake-{role}"
    for fields in ({"tier": "High"}, {"size": "Medium"}, {"tier": None}):
        assert machine.builder_runner(cfg, personas, put(cfg, "8", runner=None, **fields), "builder") == "fake-builder"


def test_small_builder_the_rework_of_a_trial_item_stays_on_the_role_runner(tmp_path, monkeypatch):
    cfg, personas, r = small_item(tmp_path, monkeypatch)
    st = run((cfg, personas, happy(r.add("reviewer", REWORK, CLOSE).add("rework", DONE))))
    assert [(s["role"], s["runner"]) for s in st["steps"]][1:] == [
        ("builder", "fake-small"), ("reviewer", "fake-reviewer"), ("rework", "fake-rework"),
        ("reviewer", "fake-reviewer")]


def test_small_builder_no_new_item_while_the_trial_is_full_or_stopped(tmp_path):
    cfg, personas = trial_setup(tmp_path, cap=1)
    st = put(cfg, "7", runner=None)
    put(cfg, "t1")
    assert machine.builder_runner(cfg, personas, st, "builder") == "fake-builder"  # full
    personas["roles"]["builder"]["small_runner_items"] = 2
    assert machine.builder_runner(cfg, personas, st, "builder") == "fake-small"
    put(cfg, "t1", rounds=2, limit=2)
    assert machine.builder_runner(cfg, personas, st, "builder") == "fake-builder"  # stopped


def test_small_builder_with_no_small_runner_uses_the_role_map(tmp_path):
    cfg, personas = trial_setup(tmp_path)
    del personas["roles"]["builder"]["small_runner"]
    assert machine.builder_runner(cfg, personas, put(cfg, "7", runner=None), "builder") == "fake-builder"


def test_trial_a_retried_build_keeps_the_small_runner_when_full_or_stopped(tmp_path):
    cfg, personas = trial_setup(tmp_path, cap=1)
    st = put(cfg, "7")
    put(cfg, "t1", rounds=2, limit=2)
    assert machine.trial(cfg, personas, "7") == "stopped"
    assert machine.builder_runner(cfg, personas, st, "builder") == "fake-small"
    assert machine.builder_runner(cfg, personas, put(cfg, "8", running=True), "builder") == "fake-small"


def test_small_builder_an_item_first_built_on_the_role_runner_stays_there(tmp_path):
    cfg, personas = trial_setup(tmp_path)
    st = put(cfg, "7", runner="fake-builder")
    assert machine.trial(cfg, personas, "7") == "open"
    assert machine.builder_runner(cfg, personas, st, "builder") == "fake-builder"


def test_small_builder_a_guard_only_on_the_small_runner_scans(tmp_path, monkeypatch):
    cfg, personas, r = small_item(tmp_path, monkeypatch)
    cfg["runners"]["fake-small"]["guard"] = True  # the role runner fake-builder has no guard
    scans = []
    monkeypatch.setattr(machine, "guard_stop", lambda cfg, st, what, extra=(): scans.append(what) or (
        "Before the builder step, a hit." if what == "the builder step" else None))
    st = run((cfg, personas, happy(r)))
    assert scans == ["the builder step"]
    assert (st["stage"], st["status"]) == ("build", "waiting")
    assert st["question"]["text"] == "Before the builder step, a hit."
    assert r.roles() == ["spec-checker"]


# --- 1 runner choice for each step, and 1 admission at a time ---

def test_small_builder_the_guard_check_and_the_step_use_1_runner_choice(tmp_path, monkeypatch):
    """The trial fills between the guard check and the step: the step still runs on the runner that the guard
    check saw, so a guard on the role runner is never skipped."""
    cfg, personas, r = small_item(tmp_path, monkeypatch)
    cfg["runners"]["fake-builder"]["guard"] = True  # the small runner fake-small has no guard
    answers = iter(["open"])
    monkeypatch.setattr(machine, "trial", lambda cfg, personas, item_id: next(answers, "full"))
    scans = []
    monkeypatch.setattr(machine, "guard_stop", lambda cfg, st, what, extra=(): scans.append(what) and None)
    st = run((cfg, personas, happy(r)))
    assert [s["runner"] for s in st["steps"] if s["role"] == "builder"] == ["fake-small"]
    assert [w for w in scans if w.endswith(" step")] == [  # the push has its own scan
        f"the {s['role']} step" for s in st["steps"] if cfg["runners"][s["runner"]].get("guard")]


def trial_locked(cfg) -> bool:
    """A second open of trial.flock with no wait: a held lock refuses it."""
    fd = os.open(state.home(cfg) / machine.TRIAL_LOCK, os.O_RDWR)
    try:
        state.lock_fd(fd, wait=False)
        state.unlock_fd(fd)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def test_trial_the_lock_is_held_at_the_save_of_the_open_step_and_free_in_the_step(tmp_path, monkeypatch):
    cfg, personas, r = small_item(tmp_path, monkeypatch)
    held, save, step = {}, state.save, machine.run_step

    def probe(cfg, st):
        if (st.get("open_step") or {}).get("role") == "builder":
            held.setdefault("save", trial_locked(cfg))
        save(cfg, st)

    def in_step(folder, prompt, timeout, runner, out, *, cfg=None):
        if runner == "fake-small":
            held["step"] = trial_locked(cfg)
        return step(folder, prompt, timeout, runner, out, cfg=cfg)

    monkeypatch.setattr(state, "save", probe)
    monkeypatch.setattr(machine, "run_step", in_step)
    st = run((cfg, personas, happy(r)))
    assert held == {"save": True, "step": False}  # the step runs with no lock: other items are not held up
    assert [s["runner"] for s in st["steps"] if s["role"] == "builder"] == ["fake-small"]


class Opened(Exception):
    """The fake step of the race test: it ends run-next right after the save of the open step."""


def test_trial_2_first_builds_at_cap_minus_1_give_1_trial_item(tmp_path, monkeypatch):
    import threading

    from wb import intake
    from wb_fakes import make_work_tree

    cfg, personas, _ = start(tmp_path, monkeypatch, "a", spec_text=GOOD_SPEC_TEXT)
    make_work_tree(cfg, "b")
    assert intake.intake(cfg, str(tmp_path / "spec.md"), "b") == []
    cfg["runners"]["fake-small"] = dict(cfg["runners"]["fake-builder"])
    personas["roles"]["builder"].update(small_runner="fake-small", small_runner_items=2)
    put(cfg, "t1")  # 1 trial item: 1 place is left
    for item_id in ("a", "b"):
        st = state.load(cfg, item_id)
        st["stage"] = "build"
        state.save(cfg, st)
    checked, both = [], threading.Event()
    real = machine.trial

    def trial(cfg, personas, item_id):  # the hook between the trial check and the save of the open step
        answer = real(cfg, personas, item_id)
        checked.append(item_id)
        if len(checked) >= 2:
            both.set()
        both.wait(1)  # with no lock the other item checks now; with the lock it waits for this save
        return answer

    runners = {}

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        runners[Path(folder).name] = runner
        raise Opened

    monkeypatch.setattr(machine, "trial", trial)
    monkeypatch.setattr(machine, "run_step", step)
    errors = []

    def go(item_id):
        try:
            machine.run_next(cfg, personas, item_id)
        except Opened:
            pass
        except BaseException as e:  # noqa: BLE001 - the test thread reports it
            errors.append(e)

    threads = [threading.Thread(target=go, args=(item_id,)) for item_id in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    assert sorted(runners.values()) == ["fake-builder", "fake-small"]
    assert sorted(state.load(cfg, i)["open_step"]["runner"] for i in ("a", "b")) == ["fake-builder", "fake-small"]
    assert (state.home(cfg) / machine.TRIAL_LOCK).is_file()  # the file stays


# --- Low tier runs the second reviewer when the spec asks ---

def _low_spec(checks: str) -> str:
    return (GOOD_SPEC_TEXT.replace("**Tier:** Medium", "**Tier:** Low")
            .replace("The tests and the review.", checks))


def test_low_tier_runs_second_review_when_spec_asks(tmp_path, monkeypatch):
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=_low_spec("The tests and the review. Codex second review."))
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "ready"
    assert r.roles() == ["spec-checker", "builder", "second-reviewer", "reviewer"]


def test_low_tier_with_cancelled_ask_runs_only_reviewer(tmp_path, monkeypatch):
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=_low_spec("Codex second review: not used."))
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "ready"
    assert r.roles() == ["spec-checker", "builder", "reviewer"]


def test_low_tier_missing_spec_runs_only_reviewer_and_writes_note_once_per_round(tmp_path, monkeypatch):
    """Rework round 1: the NOTE marker names the step under review (the build or the rework), so each review round
    notes a missing spec once."""
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=_low_spec("Codex second review."))
    Path(state.load(cfg, "7")["spec"]["path"]).unlink()
    happy(r.add("reviewer", REWORK, CLOSE).add("rework", DONE))
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "ready"
    assert r.roles() == ["spec-checker", "builder", "reviewer", "rework", "reviewer"]
    log = state.item_dir(cfg, "7") / "run.log"
    assert log.is_file()
    notes = [line for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("NOTE:")]
    assert len(notes) == 2 and all("cannot read spec" in n for n in notes)
    assert notes[0].startswith("NOTE: item 7 step 2: ") and notes[1].startswith("NOTE: item 7 step 4: ")


def test_low_tier_none_spec_path_runs_only_reviewer_and_writes_note_once(tmp_path, monkeypatch):
    cfg, _, _ = start(tmp_path, monkeypatch, spec_text=_low_spec("Codex second review."))
    st = state.load(cfg, "7")
    st["stage"] = "review"
    st["spec"]["path"] = None
    assert machine.roles_of(st, cfg) == ("reviewer",)
    assert machine.roles_of(st, cfg) == ("reviewer",)
    log = state.item_dir(cfg, "7") / "run.log"
    notes = [line for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("NOTE:")]
    assert len(notes) == 1 and "cannot read spec" in notes[0]


@pytest.mark.parametrize("tier", ["Medium", "High"])
def test_medium_and_high_do_not_read_spec_in_roles_of(tmp_path, monkeypatch, tier):
    cfg, _, _ = start(tmp_path, monkeypatch, spec_text=GOOD_SPEC_TEXT.replace("**Tier:** Medium", f"**Tier:** {tier}"))
    st = state.load(cfg, "7")
    Path(st["spec"]["path"]).unlink()
    st["stage"] = "review"
    assert machine.roles_of(st, cfg) == ("second-reviewer", "reviewer")
    assert not (state.item_dir(cfg, "7") / "run.log").exists()


@pytest.mark.parametrize("change", ["unlink", "edit"])
def test_low_tier_spec_change_after_reviewer_finishes_does_not_wedge(tmp_path, monkeypatch, change):
    """If the spec vanishes or stops asking after reviewer already completed in review_pass, run_next finishes cleanly."""
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=_low_spec("Codex second review."))
    st = state.load(cfg, "7")
    st.update(stage="review", status="running", review_pass={"reviewer": 0})
    state.save(cfg, st)
    spec_path = Path(st["spec"]["path"])
    if change == "unlink":
        spec_path.unlink()
    else:
        spec_path.write_text(_low_spec("Unit tests only."), encoding="utf-8")
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"], st["review_pass"]) == ("delivery", "ready", {})
    assert r.roles() == []


@pytest.mark.parametrize("change", ["unlink", "edit"])
def test_low_tier_spec_change_after_reviewer_finishes_publishes_ready_once(tmp_path, monkeypatch, change):
    """the ready of the path with no review role left is published once: 1 ready event with
    the tier, 1 ADO sync of ready and 1 start of the third review."""
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=_low_spec("Codex second review."))
    happy(r)
    st = state.load(cfg, "7")
    st.update(stage="review", status="running", review_pass={"reviewer": 0})
    state.save(cfg, st)
    spec_path = Path(st["spec"]["path"])
    if change == "unlink":
        spec_path.unlink()
    else:
        spec_path.write_text(_low_spec("Unit tests only."), encoding="utf-8")
    syncs, thirds = [], []

    def on_disk(item_id):  # the state.json of the item at the moment of the call
        saved = state.load(cfg, item_id)
        return saved["stage"], saved["status"]

    monkeypatch.setattr(ado, "sync", lambda cfg_, item_id, transition: syncs.append(
        (item_id, transition, on_disk(item_id))) or "")
    monkeypatch.setattr(third, "start", lambda cfg_, st_: thirds.append((st_["id"], on_disk(st_["id"]))))
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    lines = (state.home(cfg) / events.FILE).read_text(encoding="utf-8").splitlines()
    ready = [e for e in map(json.loads, lines) if e["kind"] == "ready"]
    assert [(e["item"], e["tier"]) for e in ready] == [("7", "Low")]
    # the publication reads a saved ready: state.json says delivery / ready when ado.sync and third.start run
    assert syncs == [("7", "ready", ("delivery", "ready"))] and thirds == [("7", ("delivery", "ready"))]
    assert r.roles() == []


def test_low_tier_spec_change_after_blocking_reviewer_goes_to_rework(tmp_path, monkeypatch):
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=_low_spec("Codex second review."))
    st = state.load(cfg, "7")
    st.update(stage="review", status="running", review_pass={"reviewer": 2}, retried=True)
    state.save(cfg, st)
    Path(st["spec"]["path"]).unlink()
    happy(r.add("rework", "bad line", DONE))
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"], st["rounds_used"]) == ("delivery", "ready", 1)
    assert r.roles() == ["rework", "rework", "reviewer"]
