"""step_start and step_end events in events.jsonl."""

from __future__ import annotations

import json

import pytest

from runner import UsageError
from wb import events, machine, state, tracker
from wb_fakes import HEAD, ONE_DOLLAR, reply, start

CLEAN = "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"


def event_lines(cfg) -> list[dict]:
    path = state.home(cfg) / events.FILE
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def payload(ev: dict) -> dict:
    return {k: v for k, v in ev.items() if k not in ("v", "time", "kind", "item")}


def test_each_step_writes_1_start_and_1_end(tmp_path, monkeypatch):
    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", "SPEC-CHECK 7: GO")
    r.add("builder", "bad last line", reply("BUILD: READY " + HEAD, ONE_DOLLAR))
    r.add("reviewer", "REVIEW: CLOSE")
    r.add("second-reviewer", CLEAN)
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "ready"
    got = event_lines(cfg)
    starts = [(i, ev) for i, ev in enumerate(got) if ev["kind"] == "step_start"]
    ends = [(i, ev) for i, ev in enumerate(got) if ev["kind"] == "step_end"]
    assert len(starts) == len(ends) == len(st["steps"]) == 5
    assert [ev["step"] for _, ev in starts] == [1, 2, 3, 4, 5]
    assert [ev["step"] for _, ev in ends] == [1, 2, 3, 4, 5]
    for (si, sev), (ei, eev), step in zip(starts, ends, st["steps"]):
        assert sev["item"] == eev["item"] == "7"
        assert si < ei
        assert payload(sev) == {"step": step["n"], "stage": step["stage"], "role": step["role"],
                                "runner": step["runner"]}
        zero = {"critical": 0, "high": 0, "medium": 0, "low": 0}  # the findings of a review
        graded = dict.fromkeys(("certain", "likely", "unlikely", "contrived", "ungraded"), 0)  # 
        assert payload(eev) == {"step": step["n"], "stage": step["stage"], "role": step["role"],
                                "runner": step["runner"], "status": step["status"], "seconds": step["seconds"],
                                "usd": step["usd"],
                                **({"findings": zero, "grades": graded} if step["role"] in ("reviewer",
                                                                                           "second-reviewer") else {})}
        assert isinstance(eev["seconds"], (int, float)) and eev["seconds"] >= 0
    assert ends[1][1]["status"] == "INVALID" and ends[2][1]["status"] == "OK" and ends[2][1]["usd"] == 1.0


def test_recover_ends_an_open_step_interrupted(tmp_path, monkeypatch):
    cfg, _, _ = start(tmp_path, monkeypatch)
    st = state.load(cfg, "7")
    before = machine.head(st["work"]["folder"])
    st["open_step"] = {"n": 1, "stage": "spec-check", "role": "spec-checker", "runner": "fake-spec-checker",
                       "run_folder": str(state.item_dir(cfg, "7") / "runs" / "001-spec-checker"),
                       "head_before": before, "start": "2026-11-27T12:00:00Z"}
    state.save(cfg, st)
    machine.recover(cfg, tracker.make(cfg), st)
    assert st["open_step"] is None
    assert st["steps"][0]["status"] == "FAILED" and st["steps"][0]["reason"] == "interrupted"
    ends = [ev for ev in event_lines(cfg) if ev["kind"] == "step_end"]
    assert len(ends) == 1 and ends[0]["item"] == "7"
    assert payload(ends[0]) == {"step": 1, "stage": "spec-check", "role": "spec-checker",
                                "runner": "fake-spec-checker", "status": "INTERRUPTED", "seconds": 0.0, "usd": None}


def test_a_step_that_did_not_start_ends(tmp_path, monkeypatch):
    cfg, _, _ = start(tmp_path, monkeypatch)
    st = state.load(cfg, "7")

    def boom(*args, **kwargs):
        raise UsageError("runner failed to start")

    monkeypatch.setattr(machine, "run_step", boom)
    with pytest.raises(UsageError, match="runner failed to start"):
        machine.run_one(cfg, tracker.make(cfg), st, "spec-checker", "fake-spec-checker")
    assert st["open_step"] is None
    got = event_lines(cfg)
    assert [ev["kind"] for ev in got] == ["step_start", "step_end"]
    assert payload(got[0]) == {"step": 1, "stage": "spec-check", "role": "spec-checker", "runner": "fake-spec-checker"}
    assert payload(got[1]) == {"step": 1, "stage": "spec-check", "role": "spec-checker", "runner": "fake-spec-checker",
                               "status": "NOT_STARTED", "seconds": 0.0, "usd": None}


@pytest.mark.parametrize("where", ["fall_back", "save"])
def test_a_death_before_the_save_after_the_step_gives_1_step_end_in_all(tmp_path, monkeypatch, where):
    """Rework 815 round 1, point 2: a run that dies after the step, before or in the save that clears
    open_step, leaves open_step on disk; recover then ends the step, and 1 step has 1 step_end."""
    cfg, _, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", "SPEC-CHECK 7: GO")
    st = state.load(cfg, "7")
    save = state.save

    def death(*args, **kwargs):
        raise RuntimeError("the run dies here")

    def save_or_die(cfg, st):  # the save that clears open_step after a step fails
        if st.get("open_step") is None and st["steps"]:
            death()
        save(cfg, st)

    with monkeypatch.context() as m:
        if where == "fall_back":
            m.setattr(machine, "fall_back", death)
        else:
            m.setattr(state, "save", save_or_die)
        with pytest.raises(RuntimeError, match="the run dies here"):
            machine.run_one(cfg, tracker.make(cfg), st, "spec-checker", "fake-spec-checker")
    st = state.load(cfg, "7")  # the state on disk after the death
    assert st["open_step"] is not None and st["open_step"]["n"] == 1
    machine.recover(cfg, tracker.make(cfg), st)
    assert st["open_step"] is None
    ends = [ev for ev in event_lines(cfg) if ev["kind"] == "step_end"]
    assert [(ev["step"], ev["status"]) for ev in ends] == [(1, "INTERRUPTED")]


@pytest.mark.parametrize("where", ["fall_back", "advance", "save"])
def test_a_death_inside_recover_gives_1_step_end_in_all(tmp_path, monkeypatch, where):
    """Rework 815 round 2, point 1: recover dies once (fall_back or advance raises, or its save that clears
    open_step fails) and leaves open_step on disk; the next recover ends the step, and 1 step has 1 step_end."""
    cfg, _, _ = start(tmp_path, monkeypatch)
    st = state.load(cfg, "7")
    st["open_step"] = {"n": 1, "stage": "spec-check", "role": "spec-checker", "runner": "fake-spec-checker",
                       "run_folder": str(state.item_dir(cfg, "7") / "runs" / "001-spec-checker"),
                       "head_before": machine.head(st["work"]["folder"]), "start": "2026-11-27T12:00:00Z"}
    state.save(cfg, st)
    save = state.save

    def death(*args, **kwargs):
        raise RuntimeError("recover dies here")

    def save_or_die(cfg, st):  # the save in recover that clears open_step fails
        if st.get("open_step") is None:
            death()
        save(cfg, st)

    with monkeypatch.context() as m:
        if where == "save":
            m.setattr(state, "save", save_or_die)
        else:
            m.setattr(machine, where, death)
        with pytest.raises(RuntimeError, match="recover dies here"):
            machine.recover(cfg, tracker.make(cfg), st)
    st = state.load(cfg, "7")  # the state on disk after the death
    assert st["open_step"] is not None and st["open_step"]["n"] == 1
    machine.recover(cfg, tracker.make(cfg), st)
    assert st["open_step"] is None
    ends = [ev for ev in event_lines(cfg) if ev["kind"] == "step_end"]
    assert [(ev["step"], ev["status"]) for ev in ends] == [(1, "INTERRUPTED")]


def test_a_failed_save_after_a_step_that_did_not_start_gives_1_step_end_in_all(tmp_path, monkeypatch):
    """Rework 815 round 2, point 2: the save in the finally block that clears open_step of a step that did
    not start fails; open_step stays on disk, recover ends the step, and 1 step has 1 step_end."""
    cfg, _, _ = start(tmp_path, monkeypatch)
    st = state.load(cfg, "7")
    save = state.save

    def boom(*args, **kwargs):
        raise UsageError("runner failed to start")

    def save_or_die(cfg, st):  # the save that clears open_step fails
        if st.get("open_step") is None:
            raise RuntimeError("the save fails")
        save(cfg, st)

    with monkeypatch.context() as m:
        m.setattr(machine, "run_step", boom)
        m.setattr(state, "save", save_or_die)
        with pytest.raises(RuntimeError, match="the save fails"):
            machine.run_one(cfg, tracker.make(cfg), st, "spec-checker", "fake-spec-checker")
    st = state.load(cfg, "7")
    assert st["open_step"] is not None and st["open_step"]["n"] == 1
    machine.recover(cfg, tracker.make(cfg), st)
    ends = [ev for ev in event_lines(cfg) if ev["kind"] == "step_end"]
    assert [(ev["step"], ev["status"]) for ev in ends] == [(1, "INTERRUPTED")]
