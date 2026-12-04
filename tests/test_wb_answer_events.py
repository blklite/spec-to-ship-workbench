"""answer and rework events in events.jsonl."""

from __future__ import annotations

import datetime as dt
import json

import pytest

import test_wb_pull
from wb import events, machine, state, tracker
from wb.cli import main
from wb_fakes import SPEC, Replies, make_cfg, make_work_tree

T0 = dt.datetime(2026, 11, 27, 12, 0, 0, tzinfo=dt.timezone.utc)


def event_lines(cfg) -> list[dict]:
    path = state.home(cfg) / events.FILE
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def payload(ev: dict) -> dict:
    return {k: v for k, v in ev.items() if k not in ("v", "time", "kind", "item")}


def wb(cfg, personas, *argv) -> int:
    try:
        return main(list(argv), cfg=cfg, personas=personas)
    except SystemExit as e:
        return e.code


def test_answer_by_main_and_default_owner_write_ended_key_and_minutes(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    st = state.new("7")
    st.update(stage="build", status="running", tier="Medium", limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st)
    tr = tracker.make(cfg)
    tr.create("7", "t", "Executing")

    now = [T0]
    monkeypatch.setattr(machine, "utc_now", lambda: now[0])
    monkeypatch.setattr(machine, "_utc", lambda t=None: (t or now[0]).strftime("%Y-%m-%dT%H:%M:%SZ"))

    machine.wait(cfg, tr, st, 2, "First question?")
    state.save(cfg, st)
    key1 = events.key(2, "First question?")

    ans = tmp_path / "ans.md"
    ans.write_text("Pick A.\n", encoding="utf-8")
    now[0] = T0 + dt.timedelta(minutes=17, seconds=40)
    assert wb(cfg, personas, "answer", "7", "--file", str(ans), "--by", "main") == 0

    # A second wait with a different text: each answer event keeps the key of the wait it ended.
    st = state.load(cfg, "7")
    now[0] = T0 + dt.timedelta(minutes=30)
    machine.wait(cfg, tr, st, 4, "Second question?")
    state.save(cfg, st)
    key2 = events.key(4, "Second question?")
    assert key1 != key2

    now[0] = T0 + dt.timedelta(minutes=35)
    assert wb(cfg, personas, "answer", "7", "--file", str(ans)) == 0  # default: owner

    answers = [ev for ev in event_lines(cfg) if ev["kind"] == "answer"]
    assert [payload(ev) for ev in answers] == [
        {"by": "main", "case": 2, "key": key1, "minutes": 17},
        {"by": "owner", "case": 4, "key": key2, "minutes": 5},
    ]
    assert {ev["item"] for ev in answers} == {"7"}
    assert wb(cfg, personas, "answer", "7", "--file", str(ans), "--by", "bot") == 2


def test_answer_of_old_wait_without_since_gives_null_minutes(tmp_path):
    cfg, personas = make_cfg(tmp_path)
    st = state.new("7")
    st.update(stage="build", status="waiting", tier="Medium",
              question={"case": 2, "text": "Legacy wait?", "run_folder": None})
    state.save(cfg, st)
    ans = tmp_path / "ans.md"
    ans.write_text("Go on.\n", encoding="utf-8")
    assert wb(cfg, personas, "answer", "7", "--file", str(ans)) == 0
    (ev,) = [e for e in event_lines(cfg) if e["kind"] == "answer"]
    assert payload(ev) == {"by": "owner", "case": 2, "key": events.key(2, "Legacy wait?"), "minutes": None}


def test_intake_of_waiting_item_writes_answer_with_old_key(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    make_work_tree(cfg, "7")
    r = Replies(monkeypatch, cfg)
    now = [T0]
    monkeypatch.setattr(machine, "utc_now", lambda: now[0])
    monkeypatch.setattr(machine, "_utc", lambda t=None: (t or now[0]).strftime("%Y-%m-%dT%H:%M:%SZ"))

    assert wb(cfg, personas, "intake", str(SPEC), "--id", "7") == 0
    assert [ev for ev in event_lines(cfg) if ev["kind"] == "answer"] == []

    r.add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "waiting"
    old_q = st["question"]
    old_key = events.key(old_q["case"], old_q["text"])

    now[0] = T0 + dt.timedelta(minutes=12)
    assert wb(cfg, personas, "intake", str(SPEC), "--id", "7") == 0

    # A second spec-check wait with a different text must not match the earlier answer's key.
    r.add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 2 questions")
    st2 = machine.run_next(cfg, personas, "7")
    new_key = events.key(st2["question"]["case"], st2["question"]["text"])
    assert new_key != old_key

    answers = [ev for ev in event_lines(cfg) if ev["kind"] == "answer"]
    assert len(answers) == 1 and answers[0]["item"] == "7"
    assert payload(answers[0]) == {"by": "main", "case": 2, "key": old_key, "minutes": 12}


def test_refused_answer_or_intake_writes_no_answer_event(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    make_work_tree(cfg, "7")
    r = Replies(monkeypatch, cfg)
    assert wb(cfg, personas, "intake", str(SPEC), "--id", "7") == 0
    r.add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    machine.run_next(cfg, personas, "7")

    ans = tmp_path / "ans.md"
    ans.write_text("Ignored.\n", encoding="utf-8")
    assert wb(cfg, personas, "answer", "7", "--file", str(ans)) == 1  # spec_questions refused

    bad_spec = tmp_path / "bad.md"
    bad_spec.write_text("# Incomplete\n", encoding="utf-8")
    assert wb(cfg, personas, "intake", str(bad_spec), "--id", "7") == 1

    assert [ev for ev in event_lines(cfg) if ev["kind"] == "answer"] == []


def test_pull_answers_writes_answer_by_owner(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    test_wb_pull.waiting(cfg, "b1")
    st = state.load(cfg, "b1")
    st["question"]["since"] = T0.strftime("%Y-%m-%dT%H:%M:%SZ")
    expected_key = events.key(st["question"]["case"], st["question"]["text"])
    state.save(cfg, st)
    monkeypatch.setattr(machine, "utc_now", lambda: T0 + dt.timedelta(minutes=8))

    queue = tmp_path / "queue"
    queue.mkdir()
    test_wb_pull.put(queue, "a1.json", test_wb_pull.good())
    assert test_wb_pull.pull(cfg, personas, queue) == 0

    (ev,) = [e for e in event_lines(cfg) if e["kind"] == "answer"]
    assert ev["item"] == "b1"
    assert payload(ev) == {"by": "owner", "case": 2, "key": expected_key, "minutes": 8}


def test_rework_writes_rework_event_and_no_answer_event(tmp_path):
    cfg, personas = make_cfg(tmp_path)
    st = state.new("w1")
    st.update(stage="delivery", status="ready", tier="Medium",
              limits={"usd": 100.0, "hours": 4.0, "rounds": 2}, rounds_used=0)
    state.save(cfg, st)

    blank = tmp_path / "blank.md"
    blank.write_text("   \n", encoding="utf-8")
    assert wb(cfg, personas, "rework", "w1", "--file", str(blank), "--by", "owner") == 1
    assert event_lines(cfg) == []

    note = tmp_path / "rework.md"
    note.write_text("Fix the edge case.\n", encoding="utf-8")
    assert wb(cfg, personas, "rework", "w1", "--file", str(note), "--by", "owner") == 0
    got = event_lines(cfg)
    assert len(got) == 1 and got[0]["kind"] == "rework" and got[0]["item"] == "w1"
    assert payload(got[0]) == {"by": "owner", "round": 1, "cause": "owner"}

    # Round 2 by main
    st = state.load(cfg, "w1")
    st.update(stage="delivery", status="ready", rounds_used=1)
    state.save(cfg, st)
    assert wb(cfg, personas, "rework", "w1", "--file", str(note), "--by", "main") == 0
    reworks = [ev for ev in event_lines(cfg) if ev["kind"] == "rework"]
    assert [payload(ev) for ev in reworks] == [{"by": "owner", "round": 1, "cause": "owner"},
                                               {"by": "main", "round": 2}]
    assert [ev for ev in event_lines(cfg) if ev["kind"] == "answer"] == []
