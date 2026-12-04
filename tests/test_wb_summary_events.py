"""(part 2): the events of the daily summary in events.jsonl.

gate, the fields of merge, wait_end, the cause of rework, the findings of a review step_end, live, deploy and
ado_state; the 5 new kinds are quiet in notify, the docs list them, and a failed append changes nothing.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import re

import pytest

import test_wb_ado
import test_wb_gate
import test_wb_pull
from conftest import ROOT
from test_wb_ado import fake  # noqa: F401 (the fixture of the fake ADO server)
from test_wb_deliver import MERGE_SHA, Item
from wb import cli, events, gate, machine, notify, state, third, tracker
from wb_fakes import HEAD, SPEC, make_cfg, make_work_tree, start

T0 = dt.datetime(2026, 11, 28, 9, 0, 0, tzinfo=dt.timezone.utc)
CLEAN = "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"
REVIEW = "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"
COMMIT = "AB12CD34" * 5
NEW_KINDS = ("gate", "wait_end", "deploy", "live", "ado_state")


def lines(cfg) -> list[dict]:
    path = state.home(cfg) / events.FILE
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def of(cfg, kind: str) -> list[dict]:
    return [{k: v for k, v in e.items() if k not in ("v", "time", "kind", "item")} for e in lines(cfg)
            if e["kind"] == kind]


def wb(cfg, personas, *argv) -> int:
    try:
        return cli.main(list(argv), cfg=cfg, personas=personas)
    except SystemExit as e:
        return e.code


def ready(cfg, item_id="7", repo=None, **values) -> dict:
    st = state.new(item_id)
    st["work"]["repo"] = repo
    st.update(stage="delivery", status="ready", tier="Medium", limits={"usd": 100.0, "hours": 4.0, "rounds": 2},
              **values)
    state.save(cfg, st)
    return st


def record_gate(cfg, personas, passed="3", failed="0", item_id="7") -> int:
    return wb(cfg, personas, "record", item_id, "gate", "--host-passed", passed, "--host-failed", failed,
              "--review", REVIEW, "--reviewer", "CLOSE", "--mutants", "1/1")


# AC 1: gate


def test_record_gate_writes_1_gate_event_pass_and_fail_when_host_failed_above_0(tmp_path):
    cfg, personas = make_cfg(tmp_path)
    ready(cfg, pushed="a" * 40, repo="widget")
    assert record_gate(cfg, personas, "3", "0") == 0
    assert record_gate(cfg, personas, "2", "1") == 0
    assert of(cfg, "gate") == [
        {"repo": "widget", "head": "a" * 40, "hosts": {"total": {"passed": 3, "failed": 0}}, "result": "pass",
         "attempt": 1},
        {"repo": "widget", "head": "a" * 40, "hosts": {"total": {"passed": 2, "failed": 1}}, "result": "fail",
         "attempt": 2}]
    assert state.load(cfg, "7")["records"]["gate_attempts"] == {"a" * 40: 2}


def test_the_attempt_counts_each_head_and_no_pushed_head_has_key_empty_and_head_null(tmp_path):
    cfg, personas = make_cfg(tmp_path)
    ready(cfg)  # no pushed head; work.repo unset: the repo is "default"
    assert record_gate(cfg, personas) == 0
    assert record_gate(cfg, personas) == 0
    st = state.load(cfg, "7")
    st["pushed"] = "b" * 40
    state.save(cfg, st)
    assert record_gate(cfg, personas) == 0
    assert [(e["repo"], e["head"], e["attempt"]) for e in of(cfg, "gate")] == [
        ("default", None, 1), ("default", None, 2), ("default", "b" * 40, 1)]
    assert state.load(cfg, "7")["records"]["gate_attempts"] == {"": 2, "b" * 40: 1}


def test_a_record_refusal_and_a_usage_error_write_no_gate_event(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    ready(cfg, pushed="a" * 40)
    monkeypatch.setattr(cli.run, "holder", lambda path: 4242)  # an active run
    assert record_gate(cfg, personas) == 1
    monkeypatch.undo()
    assert wb(cfg, personas, "record", "7", "gate", "--host-passed", "1", "--host-failed", "0", "--review", REVIEW,
              "--reviewer", "CLOSE", "--mutants", "1/1", "--second", REVIEW) == 2
    assert of(cfg, "gate") == [] and "gate_attempts" not in state.load(cfg, "7")["records"]


@pytest.fixture
def g(tmp_path, monkeypatch):
    return test_wb_gate.Gate(tmp_path, monkeypatch)


def test_wb_gate_pass_fail_and_conflict_write_1_gate_event_each(g):
    assert g.run().startswith("PASS ")
    g.host("h2", suite="..F\n1 failed, 2 passed in 0.1s\n")
    assert g.run().startswith("FAIL ")
    g.new_head("a.txt", "the item\n")
    g.move_main("a.txt", "the base\n")
    assert g.run() == "CONFLICT a.txt"
    first = g.state()["steps"][0]["head_after"]
    rows = of(g.cfg, "gate")
    assert rows[:2] == [
        {"repo": "default", "head": rows[0]["head"], "hosts": {"h1": {"passed": 4, "failed": 0},
                                                               "h2": {"passed": 4, "failed": 0}},
         "result": "pass", "attempt": 1},
        {"repo": "default", "head": rows[0]["head"], "hosts": {"h1": {"passed": 4, "failed": 0},
                                                               "h2": {"passed": 2, "failed": 1}},
         "result": "fail", "attempt": 2}]
    assert rows[2] == {"repo": "default", "head": g.head, "hosts": {}, "result": "conflict", "attempt": 1}
    assert rows[0]["head"] != g.head and first == g.head  # new_head moved each step to the new head
    assert g.state()["records"]["gate_attempts"] == {rows[0]["head"]: 2, g.head: 1}
    assert len(g.events("gate_failed")) == 1  # it stays


def test_a_stop_of_wb_gate_writes_no_gate_event(g):
    g.host("h1", suite=("no counts here\n", 0))
    assert g.run().startswith("STOP ")
    assert of(g.cfg, "gate") == [] and "gate_attempts" not in g.state()["records"]


@pytest.fixture
def item(tmp_path, monkeypatch):
    return Item(tmp_path, monkeypatch)


def test_the_gate_of_wb_deliver_writes_1_gate_event(item):
    assert item.run() == f"MERGED {MERGE_SHA}"
    assert of(item.cfg, "gate") == [{"repo": "default", "head": item.head,
                                     "hosts": {"total": {"passed": 15, "failed": 1}}, "result": "fail",
                                     "attempt": 1}]


# AC 2: merge


def test_the_merge_event_of_wb_deliver_has_repo_tier_pr_and_ado(item):
    assert item.run() == f"MERGED {MERGE_SHA}"
    (merge,) = of(item.cfg, "merge")
    assert {k: merge[k] for k in ("repo", "tier", "pr", "ado")} == {"repo": "default", "tier": "Medium", "pr": 5,
                                                                    "ado": 7}


def test_the_merge_event_of_wb_record_with_no_pr_record_and_a_part_id(tmp_path):
    cfg, personas = make_cfg(tmp_path)
    ready(cfg, "830", repo="widget")
    ready(cfg, "830-b")
    st = state.load(cfg, "830-b")
    st["tier"] = "Low"
    state.save(cfg, st)
    assert wb(cfg, personas, "record", "830", "pr", "--number", "12") == 0
    for item_id in ("830", "830-b"):
        assert wb(cfg, personas, "record", item_id, "merge", "--sha", "c" * 40, "--by", "main") == 0
    got = [{k: e[k] for k in ("repo", "tier", "pr", "ado")} for e in of(cfg, "merge")]
    assert got == [{"repo": "widget", "tier": "Medium", "pr": 12, "ado": 830},
                   {"repo": "default", "tier": "Low", "pr": None, "ado": None}]


# AC 3: wait_end


def waiting(cfg, item_id="7", case=2, text="Pick A or B?", minutes_ago=0, **values) -> dict:
    since = (T0 - dt.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st = state.new(item_id)
    st.update(stage="build", status="waiting", tier="Medium", limits={"usd": 100.0, "hours": 4.0, "rounds": 2},
              question={"case": case, "text": text, "run_folder": None, "since": since}, **values)
    state.save(cfg, st)
    return st


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(machine, "utc_now", lambda: T0)


def test_wait_end_on_answer(tmp_path, clock):
    cfg, personas = make_cfg(tmp_path)
    waiting(cfg, minutes_ago=9)
    ans = tmp_path / "a.md"
    ans.write_text("A.\n", encoding="utf-8")
    assert wb(cfg, personas, "answer", "7", "--file", str(ans)) == 0
    key = events.key(2, "Pick A or B?")
    assert of(cfg, "wait_end") == [{"key": key, "minutes": 9, "how": "answer"}]
    assert of(cfg, "answer") == [{"by": "owner", "case": 2, "key": key, "minutes": 9}]  # it stays


def test_wait_end_on_pull_answers(tmp_path, clock):
    cfg, personas = make_cfg(tmp_path)
    test_wb_pull.waiting(cfg, "b1")
    st = state.load(cfg, "b1")
    st["question"]["since"] = (T0 - dt.timedelta(minutes=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    state.save(cfg, st)
    queue = tmp_path / "queue"
    queue.mkdir()
    test_wb_pull.put(queue, "a1.json", test_wb_pull.good())
    assert test_wb_pull.pull(cfg, personas, queue) == 0
    q = st["question"]
    assert of(cfg, "wait_end") == [{"key": events.key(q["case"], q["text"]), "minutes": 4, "how": "answer"}]


def test_wait_end_on_a_new_intake(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    make_work_tree(cfg, "7")
    assert wb(cfg, personas, "intake", str(SPEC), "--id", "7") == 0
    st = state.load(cfg, "7")
    st.update(status="waiting", question={"case": 2, "text": "Amend?", "run_folder": None})
    state.save(cfg, st)
    assert wb(cfg, personas, "intake", str(SPEC), "--id", "7") == 0
    assert of(cfg, "wait_end") == [{"key": events.key(2, "Amend?"), "minutes": None, "how": "answer"}]


class Tty(io.StringIO):
    def isatty(self):
        return True


def test_wait_end_on_approve_of_case_3(tmp_path, clock):
    cfg, personas = make_cfg(tmp_path)
    spec = tmp_path / "spec.md"
    spec.write_bytes(b"the spec\n")
    import hashlib

    st = waiting(cfg, case=3, text="High tier.", minutes_ago=30,
                 spec={"path": str(spec), "sha256": hashlib.sha256(b"the spec\n").hexdigest()})
    st["work"]["url"] = "https://github.com/example/widget.git"
    state.save(cfg, st)
    why, _ = machine.approve(cfg, "7", "high", None, Tty("7\n"), io.StringIO())
    assert why is None and state.load(cfg, "7")["status"] == "running"
    assert of(cfg, "wait_end") == [{"key": events.key(3, "High tier."), "minutes": 30, "how": "approve"}]
    assert of(cfg, "answer") == []  # approve writes no answer event, as before


def test_wait_end_on_record_by_hand(tmp_path, clock):
    cfg, personas = make_cfg(tmp_path)
    waiting(cfg, minutes_ago=2, records={**state.new("7")["records"], "merge": {"sha": "c" * 40}})
    assert wb(cfg, personas, "record", "7", "by-hand", "--note", "done by hand") == 0
    assert of(cfg, "wait_end") == [{"key": events.key(2, "Pick A or B?"), "minutes": 2, "how": "close"}]


def test_no_wait_no_wait_end(tmp_path):
    cfg, personas = make_cfg(tmp_path)
    ready(cfg, records={**state.new("7")["records"], "merge": {"sha": "c" * 40}})
    assert wb(cfg, personas, "record", "7", "by-hand", "--note", "done by hand") == 0
    ready(cfg, "8")
    note = tmp_path / "n.md"
    note.write_text("Fix it.\n", encoding="utf-8")
    assert wb(cfg, personas, "rework", "8", "--file", str(note), "--by", "main") == 0
    waiting(cfg, "9")
    assert wb(cfg, personas, "answer", "9", "--file", str(note)) == 0
    assert wb(cfg, personas, "answer", "9", "--file", str(note)) == 1  # a refusal: no wait ends
    assert [e["item"] for e in lines(cfg) if e["kind"] == "wait_end"] == ["9"]


# AC 4: cause


@pytest.mark.parametrize("argv, cause", [
    (["--by", "owner"], "owner"), (["--by", "main"], None),
    *[(["--by", "main", "--cause", c], c) for c in ("reviewer", "second-reviewer", "third-reviewer", "gate",
                                                     "owner")]])
def test_the_cause_of_wb_rework(tmp_path, monkeypatch, argv, cause):
    monkeypatch.setattr(gate, "refresh_base", lambda cfg, st: "0" * 40)
    cfg, personas = make_cfg(tmp_path)
    ready(cfg)
    note = tmp_path / "n.md"
    note.write_text("Fix it.\n", encoding="utf-8")
    assert wb(cfg, personas, "rework", "7", "--file", str(note), *argv) == 0
    (ev,) = of(cfg, "rework")
    assert ev == {"by": argv[1], "round": 1, **({"cause": cause} if cause else {})}


def test_a_bad_cause_is_a_usage_error(tmp_path):
    cfg, personas = make_cfg(tmp_path)
    ready(cfg)
    note = tmp_path / "n.md"
    note.write_text("Fix it.\n", encoding="utf-8")
    assert wb(cfg, personas, "rework", "7", "--file", str(note), "--by", "main", "--cause", "auto") == 2
    assert of(cfg, "rework") == [] and state.load(cfg, "7")["status"] == "ready"


# the verify lines and the SECOND-REVIEW line count only when the second review has findings (HIGH1)
VERIFIED = ("1. Certain [High] a.py:1 - the field is wrong\n[High] Certain a.py:1 - x (blocking)\n"
            "SECOND-REVIEW: 1 findings (1 certain, 0 likely, 0 unlikely, 0 contrived, 0 not verified)\n")
REWORK2 = VERIFIED + "[Critical] Likely b.py:2 - y (blocking)\nREVIEW: REWORK - 2 blocking"
HIGH1 = "[High] a.py:1 x\n\nCODE-REVIEW: 1 findings (0 critical, 1 high, 0 medium, 0 low)"


# a second-review High starts a round only through the reviewer, who verified it: the cause is the reviewer
@pytest.mark.parametrize("reviewer, second, cause", [(REWORK2, CLEAN, "reviewer"),
                                                     (VERIFIED + "REVIEW: REWORK - 1 blocking", HIGH1, "reviewer"),
                                                     (REWORK2, HIGH1, "reviewer")])
def test_the_automatic_move_to_rework_writes_1_rework_event(tmp_path, monkeypatch, reviewer, second, cause):
    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", "SPEC-CHECK 7: GO").add("builder", "BUILD: READY " + HEAD)
    r.add("reviewer", reviewer).add("second-reviewer", second).add("rework", "REWORK: BLOCKED - stop here")
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "waiting" and st["stage"] == "rework"
    assert of(cfg, "rework") == [{"by": "auto", "round": 1, "cause": cause}]


def test_a_wait_at_the_round_limit_and_the_rework_an_answer_starts_write_no_rework_event(tmp_path, monkeypatch):
    cfg, personas, r = start(tmp_path, monkeypatch)
    st = state.load(cfg, "7")
    st["limits"]["rounds"] = 0
    state.save(cfg, st)
    r.add("spec-checker", "SPEC-CHECK 7: GO").add("builder", "BUILD: READY " + HEAD)
    r.add("reviewer", REWORK2).add("second-reviewer", CLEAN).add("rework", "REWORK: BLOCKED - stop here")
    st = machine.run_next(cfg, personas, "7")
    assert (st["status"], st["question"]["case"]) == ("waiting", 4)
    ans = tmp_path / "a.md"
    ans.write_text("Go on.\n", encoding="utf-8")
    assert wb(cfg, personas, "answer", "7", "--file", str(ans)) == 0
    st = machine.run_next(cfg, personas, "7")
    assert st["steps"][-1]["role"] == "rework"
    assert of(cfg, "rework") == []


# AC 5: findings


def review_ends(cfg) -> dict:
    return {e["role"]: e for e in of(cfg, "step_end") if e["role"] in ("reviewer", "second-reviewer")}


def test_the_step_end_of_the_reviewer_and_the_second_reviewer_has_findings(tmp_path, monkeypatch):
    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", "SPEC-CHECK 7: GO").add("builder", "BUILD: READY " + HEAD)
    r.add("reviewer", "REVIEW: CLOSE")
    r.add("second-reviewer", "CODE-REVIEW: 3 findings (0 critical, 0 high, 1 medium, 2 low)")
    real = machine.run_step  # the fake reply.txt is the final text: the reviewer's here has 3 finding lines

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        c = real(folder, prompt, timeout, runner, out, cfg=cfg)
        if runner == "fake-reviewer":
            (out / "reply.txt").write_text("1. Likely [Medium] m.py:1 - m\n2. Contrived [Low] n.py:2 - n\n"
                                           "3. Not verified [Low] o.py:3 - o\n[High] Likely a.py:1 x (not blocking)\n"
                                           "[Low] b.py:2 y\n  [Low] c\nnot a [Medium] one\n\nSECOND-REVIEW: 3 findings"
                                           " (0 certain, 1 likely, 0 unlikely, 1 contrived, 1 not verified)\n"
                                           "REVIEW: CLOSE\n", encoding="utf-8")
        return c

    monkeypatch.setattr(machine, "run_step", step)
    assert machine.run_next(cfg, personas, "7")["status"] == "ready"  # REVIEW: CLOSE and 0 critical or high
    ends = review_ends(cfg)
    assert ends["reviewer"]["findings"] == {"critical": 0, "high": 1, "medium": 0, "low": 2}
    assert ends["second-reviewer"]["findings"] == {"critical": 0, "high": 0, "medium": 1, "low": 2}
    assert all("findings" not in e for e in of(cfg, "step_end") if e["role"] in ("spec-checker", "builder"))


def test_counts_that_do_not_add_up_or_another_line_give_no_findings_field(tmp_path, monkeypatch):
    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", "SPEC-CHECK 7: GO").add("builder", "BUILD: READY " + HEAD)
    r.add("reviewer", "REVIEW: CLOSE")
    r.add("second-reviewer", "CODE-REVIEW: 0 findings (0 critical, 1 high, 0 medium, 0 low)")
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "ready"  # the line has an outcome: the run goes on
    (second,) = [e for e in of(cfg, "step_end") if e["role"] == "second-reviewer"]
    assert "findings" not in second and second["status"] == "OK"  # the bad sum: the event stays, with no field


def test_an_unreadable_reviewer_reply_gives_no_findings_field_and_never_stops(tmp_path):
    step = {"run_folder": str(tmp_path / "gone"), "last_line": "REVIEW: CLOSE"}
    assert machine.findings("reviewer", step) == {}
    assert machine.findings("second-reviewer", {"last_line": "REVIEW: CLOSE"}) == {}
    assert machine.findings("second-reviewer", {"last_line": None}) == {}


def test_a_step_with_no_outcome_has_no_findings(tmp_path, monkeypatch):
    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", "SPEC-CHECK 7: GO").add("builder", "BUILD: READY " + HEAD)
    r.add("reviewer", "no verdict", "REVIEW: REWORK - 0 blocking", "REVIEW: CLOSE").add("second-reviewer", CLEAN)
    st = machine.run_next(cfg, personas, "7")  # INVALID, then OK with no outcome: the second ends in a wait
    reviewers = [e for e in of(cfg, "step_end") if e["role"] == "reviewer"]
    assert [e["status"] for e in reviewers] == ["INVALID", "OK"] and st["steps"][-1]["outcome"] is None
    assert all("findings" not in e for e in reviewers)


def third_item(tmp_path, monkeypatch):
    import test_wb_third_review as t

    return t, *t.ready_item(tmp_path, monkeypatch)


@pytest.mark.parametrize("text, line, findings", [
    (t := "[High] a\n\nCODE-REVIEW: 1 findings (0 critical, 1 high, 0 medium, 0 low)", t.splitlines()[-1],
     {"critical": 0, "high": 1, "medium": 0, "low": 0}),
    ("x\n\nCODE-REVIEW: 4 findings (0 critical, 1 high, 0 medium, 0 low)",
     "CODE-REVIEW: 4 findings (0 critical, 1 high, 0 medium, 0 low)", None),
    ("x\n\nno review line", "no review line", None)])
def test_a_done_third_review_writes_1_step_end(tmp_path, monkeypatch, text, line, findings):
    t, cfg, personas, st = third_item(tmp_path, monkeypatch)
    before = len(lines(cfg))
    t.Steps(monkeypatch, text=text, line=line)
    assert third.review(cfg, personas, "7", st["pushed"])["status"] == "done"
    new = lines(cfg)[before:]
    assert len(new) == 1 and new[0]["kind"] == "step_end"
    ev = {k: v for k, v in new[0].items() if k not in ("v", "time", "kind", "item")}
    assert ev == {"role": "third-reviewer", "head": st["pushed"], "status": "OK", "seconds": 12.5, "usd": 0.25,
                  **({"findings": findings} if findings else {})}


def test_a_third_review_not_run_writes_none(tmp_path, monkeypatch):
    t, cfg, personas, st = third_item(tmp_path, monkeypatch)
    before = lines(cfg)
    t.Steps(monkeypatch, status="TIMEOUT")
    assert third.review(cfg, personas, "7", st["pushed"])["status"] == "not run"
    assert lines(cfg) == before


# AC 6: live


def merged(cfg, item_id="7", **values) -> dict:
    return ready(cfg, item_id, records={**state.new(item_id)["records"], "merge": {"sha": "c" * 40, "done": "due"}},
                 **values)


def test_live_done_writes_1_live_event_and_open_and_refusals_write_none(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    merged(cfg)
    assert wb(cfg, personas, "record", "7", "live", "--open", "turn  it on") == 0
    assert wb(cfg, personas, "record", "7", "live", "--done", "not open") == 1
    monkeypatch.setattr(cli.run, "holder", lambda path: 4242)
    assert wb(cfg, personas, "record", "7", "live", "--done", "turn it on") == 1
    monkeypatch.undo()
    assert of(cfg, "live") == []
    assert wb(cfg, personas, "record", "7", "live", "--done", "turn it on") == 0
    assert of(cfg, "live") == [{"note": "turn it on"}]
    assert wb(cfg, personas, "record", "7", "live", "--done", "turn it on") == 1  # done already: a refusal
    assert len(of(cfg, "live")) == 1


# AC 7: deploy


def deploy(cfg, personas, *extra, commit=COMMIT, item_id="7") -> int:
    return wb(cfg, personas, "record", item_id, "deploy", "--commit", commit, "--passed", "10", "--failed", "0",
              "--doctor", "ok", *extra)


def test_deploy_appends_a_record_and_writes_1_event_each_call(tmp_path, capsys):
    cfg, personas = make_cfg(tmp_path)
    merged(cfg)
    assert deploy(cfg, personas) == 0
    assert wb(cfg, personas, "record", "7", "deploy", "--commit", "d" * 40, "--passed", "9", "--failed", "2",
              "--doctor", "fail") == 0
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD OK 7 deploy"] * 2
    recs = state.load(cfg, "7")["records"]["deploys"]
    assert [{k: d[k] for k in ("commit", "tests", "doctor")} for d in recs] == [
        {"commit": COMMIT.lower(), "tests": {"passed": 10, "failed": 0}, "doctor": "ok"},
        {"commit": "d" * 40, "tests": {"passed": 9, "failed": 2}, "doctor": "fail"}]
    assert all(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", d["time"]) for d in recs)
    assert of(cfg, "deploy") == [{k: d[k] for k in ("commit", "tests", "doctor")} for d in recs]


@pytest.mark.parametrize("argv", [
    ["--commit", "g" * 40, "--passed", "1", "--failed", "0", "--doctor", "ok"],
    ["--commit", "a" * 39, "--passed", "1", "--failed", "0", "--doctor", "ok"],
    ["--commit", "a" * 40, "--passed", "-1", "--failed", "0", "--doctor", "ok"],
    ["--commit", "a" * 40, "--passed", "1", "--failed", "x", "--doctor", "ok"],
    ["--commit", "a" * 40, "--passed", "1", "--failed", "0", "--doctor", "OK"],
    ["--commit", "a" * 40, "--passed", "1", "--failed", "0"],
    ["--passed", "1", "--failed", "0", "--doctor", "ok"],
    ["--commit", "a" * 40, "--failed", "0", "--doctor", "ok"],
    ["--commit", "a" * 40, "--passed", "1", "--doctor", "ok"]])
def test_a_bad_or_missing_deploy_option_is_a_usage_error(tmp_path, argv):
    cfg, personas = make_cfg(tmp_path)
    merged(cfg)
    assert wb(cfg, personas, "record", "7", "deploy", *argv) == 2
    assert "deploys" not in state.load(cfg, "7")["records"] and of(cfg, "deploy") == []


def test_deploy_with_no_merge_record_or_an_active_run_refuses(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    ready(cfg)
    assert deploy(cfg, personas) == 1
    assert capsys.readouterr().out == "WB: RECORD REFUSE 7 - item 7 has no merge record\n"
    merged(cfg, "8")
    monkeypatch.setattr(cli.run, "holder", lambda path: 4242)
    assert deploy(cfg, personas, item_id="8") == 1
    assert "pid 4242" in capsys.readouterr().out
    assert of(cfg, "deploy") == []
    assert "deploys" not in state.load(cfg, "7")["records"] and "deploys" not in state.load(cfg, "8")["records"]


# AC 8: ado_state


def ado_cfg(tmp_path):
    cfg, _ = make_cfg(tmp_path)
    test_wb_ado.turn_on(cfg, tmp_path)
    return cfg


def test_a_patch_with_a_2xx_reply_writes_1_ado_state(tmp_path, fake):
    cfg = ado_cfg(tmp_path)
    fake.items["7"] = {"state": "New", "rev": 1}
    assert machine.ado.sync(cfg, "7", "build") == "Executing"
    assert of(cfg, "ado_state") == [{"ado": 7, "state": "Executing"}]


def test_a_2xx_patch_then_a_bad_reply_writes_ado_state_and_ado_failed(tmp_path, fake, monkeypatch):
    cfg = ado_cfg(tmp_path)
    fake.items["7"] = {"state": "New", "rev": 1}
    real = machine.ado._call

    def call(s, token, method, path, body=None):
        reply = real(s, token, method, path, body)
        return {"no": "rev"} if method == "PATCH" else reply

    monkeypatch.setattr(machine.ado, "_call", call)
    assert machine.ado.sync(cfg, "7", "build") == "failed (bad response)"
    assert of(cfg, "ado_state") == [{"ado": 7, "state": "Executing"}] and len(of(cfg, "ado_failed")) == 1


def test_no_patch_a_refused_patch_held_off_and_a_part_id_write_no_ado_state(tmp_path, fake):
    cfg = ado_cfg(tmp_path)
    fake.items["7"] = {"state": "Executing", "rev": 1}
    assert machine.ado.sync(cfg, "7", "build") == "Executing"  # the wanted state: no PATCH
    fake.items["8"] = {"state": "Closed", "rev": 1}
    assert machine.ado.sync(cfg, "8", "build") == "held (Closed)"
    fake.items["9"] = {"state": "New", "rev": 1}
    fake.answer["PATCH"] = (409, b"{}")
    assert machine.ado.sync(cfg, "9", "build") == "failed (HTTP 409)"
    assert machine.ado.sync(cfg, "9-b", "build") == ""
    cfg["ado"]["enabled"] = False
    del fake.answer["PATCH"]
    assert machine.ado.sync(cfg, "9", "build") == ""
    assert of(cfg, "ado_state") == []


# AC 9: quiet


def test_the_new_kinds_are_quiet():
    assert set(NEW_KINDS) <= notify.QUIET_KINDS


# AC 10: docs


def test_the_events_docstring_the_cli_and_the_readme_list_each_kind_field_and_command():
    readme = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    flat = " ".join(readme.split())
    doc = " ".join(events.__doc__.split())
    for text in (doc, flat):
        for part in ("gate (repo, head, hosts, result, attempt)", "wait_end (key, minutes, how)",
                     "deploy (commit, tests, doctor)", "live (note)", "ado_state (ado, state)",
                     "rework (by, round, cause)", "merge (sha, by, done, repo, tier, pr, ado",
                     "findings"):
            assert part in text.replace("`", ""), (part, text is doc)
    for part in ("python -m wb record <id> deploy --commit <sha40> --passed <n> --failed <n> --doctor <ok|fail>",
                 "[--cause <reviewer|second-reviewer|third-reviewer|gate|owner>]"):
        assert part in readme and part in cli.__doc__
    assert "`deploy --commit" in readme and "records.gate_attempts" in readme and "records.deploys" in readme
    assert "gate, wait_end, deploy, live and ado_state" in " ".join(notify.__doc__.split())
    assert "`gate`, `wait_end`, `deploy`, `live` and `ado_state`" in flat
    assert "1 step_end event" in " ".join(third.__doc__.split())


# AC 11: a failed append


TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def scrub(value, root: str):
    """The state with each time left out and the test folder as X: 2 runs at 2 times compare equal."""
    if isinstance(value, dict):
        return {k: scrub(v, root) for k, v in value.items() if not (isinstance(v, str) and TIME.fullmatch(v))}
    if isinstance(value, list):
        return [scrub(v, root) for v in value]
    return value.replace(root, "X") if isinstance(value, str) else value


def test_a_failed_append_changes_no_record_exit_code_or_state(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(gate, "refresh_base", lambda cfg, st: "0" * 40)
    def run_all(name: str):
        (tmp_path / name).mkdir()
        cfg, personas = make_cfg(tmp_path / name)
        state.home(cfg).mkdir(parents=True, exist_ok=True)
        if name == "bad":
            (state.home(cfg) / events.FILE).mkdir()  # each append fails with an OSError
        merged(cfg, pushed="a" * 40)
        ready(cfg, "8")
        waiting(cfg, "9")
        note = tmp_path / "n.md"
        note.write_text("Fix.\n", encoding="utf-8")
        codes = [record_gate(cfg, personas), deploy(cfg, personas),
                 wb(cfg, personas, "record", "7", "live", "--open", "on"),
                 wb(cfg, personas, "record", "7", "live", "--done", "on"),
                 wb(cfg, personas, "record", "7", "merge", "--sha", "e" * 40, "--by", "main"),
                 wb(cfg, personas, "rework", "8", "--file", str(note), "--by", "owner", "--cause", "gate"),
                 wb(cfg, personas, "answer", "9", "--file", str(note))]
        out = capsys.readouterr()
        return codes, out.out, scrub({i: state.load(cfg, i) for i in ("7", "8", "9")}, str(tmp_path / name)), out.err

    good, bad = run_all("ok"), run_all("bad")
    assert good[:3] == bad[:3] and good[0] == [0] * 7
    assert good[3] == "" and "event of item" in bad[3]  # the warning of the failed append
    assert bad[2]["7"]["records"]["gate_attempts"] == {"a" * 40: 1} and len(bad[2]["7"]["records"]["deploys"]) == 1
