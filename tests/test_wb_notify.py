"""the event lines of wb (events.py) and `wb notify`, the pushes to the owner's phone."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
from zoneinfo import ZoneInfo

import pytest

from conftest import ROOT
from wb import events, machine, notify, pester, state
from wb.cli import main
from wb_fakes import HEAD, ONE_DOLLAR, SPEC, Replies, make_cfg, make_work_tree, reply

SHA = "0123456789abcdef0123456789abcdef01234567"
CLEAN = "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"


def lines(cfg) -> list[dict]:
    path = events.state.home(cfg) / events.FILE
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


# AC 1: the line

APPENDER = """
import sys
from wb import events
cfg = {"state": {"home": sys.argv[1]}}
for n in range(400):
    events.append(cfg, "fyi", sys.argv[2], n=n, a="a" * 200, b="b" * 200, c="c" * 200, d="d" * 200, e="e" * 100)
"""


def test_2_processes_append_whole_lines(tmp_path):
    cfg, _ = make_cfg(tmp_path)
    home = events.state.home(cfg)
    home.mkdir()
    procs = [subprocess.Popen([sys.executable, "-c", APPENDER, str(home), who], cwd=ROOT) for who in ("p1", "p2")]
    assert [p.wait(timeout=120) for p in procs] == [0, 0]
    raw = (home / events.FILE).read_bytes()
    assert raw.count(b"\n") == 800 and raw.endswith(b"\n")
    got = lines(cfg)
    assert all(len(json.dumps(x)) > 1000 for x in got)  # 1 KB each
    for who in ("p1", "p2"):
        assert [x["n"] for x in got if x["item"] == who] == list(range(400))
    assert {(x["v"], x["kind"]) for x in got} == {(1, "fyi")} and all(x["time"].endswith("Z") for x in got)
    if sys.platform != "win32":
        assert (home / events.FILE).stat().st_mode & 0o777 == 0o600


def test_each_text_is_cut_at_200_characters(tmp_path):
    cfg, _ = make_cfg(tmp_path)
    events.state.home(cfg).mkdir()
    events.append(cfg, "wait", "7", case=2, text="x" * 300, key=events.key(2, "x" * 300))
    (line,) = lines(cfg)
    assert line["text"] == "x" * 200 and line["case"] == 2
    assert line["key"] == hashlib.sha256(("2\n" + "x" * 300).encode()).hexdigest()[:16]  # of the whole text
    assert list(line)[:4] == ["v", "time", "kind", "item"]


def test_append_error_warns(tmp_path, capsys):
    cfg, _ = make_cfg(tmp_path)  # no state home yet: the open fails
    events.append(cfg, "intake", "7")
    out, err = capsys.readouterr()
    assert out == "" and err.count("\n") == 1 and err.startswith("wb: the intake event of item 7 was not written")


# AC 2: the sites


def wb(cfg, personas, *argv) -> int:
    return main(list(argv), cfg=cfg, personas=personas)


def flow_start(tmp_path, monkeypatch):
    """An intake through the command line, with the work tree: (cfg, personas, replies)."""
    cfg, personas = make_cfg(tmp_path)
    make_work_tree(cfg, "7")
    r = Replies(monkeypatch, cfg)
    assert wb(cfg, personas, "intake", str(SPEC), "--id", "7") == 0
    return cfg, personas, r


def answer(cfg, personas, tmp_path) -> None:
    (tmp_path / "answer.md").write_text("go on", encoding="utf-8")
    assert wb(cfg, personas, "answer", "7", "--file", str(tmp_path / "answer.md")) == 0


def test_each_site_writes_1_line(tmp_path, monkeypatch):
    cfg, personas, r = flow_start(tmp_path, monkeypatch)
    st = state.load(cfg, "7")
    st["usd"] = 32.0  # 80 percent of $40: the dollar alert after the first step
    state.save(cfg, st)
    r.add("spec-checker", "SPEC-CHECK 7: GO").add("builder", "not ok", "BUILD: BLOCKED - x")
    st = machine.run_next(cfg, personas, "7")
    answer(cfg, personas, tmp_path)
    r.add("builder", "BUILD: READY " + HEAD).add("reviewer", "REVIEW: CLOSE").add("second-reviewer", CLEAN)
    machine.run_next(cfg, personas, "7")
    assert wb(cfg, personas, "record", "7", "merge", "--sha", SHA, "--by", "owner") == 0
    got = lines(cfg)
    assert [x["kind"] for x in got] == [
        "intake",
        "step_start", "step_end", "budget_alert",
        "step_start", "build", "step_end", "step_failed",
        "step_start", "build", "step_end", "wait",
        "answer", "wait_end",
        "step_start", "build", "step_end",
        "step_start", "step_end",
        "step_start", "step_end", "ready",
        "merge",
    ]
    assert {x["item"] for x in got} == {"7"}
    orig = [x for x in got if x["kind"] not in ("step_start", "step_end", "answer", "wait_end")]
    strip = [{k: v for k, v in x.items() if k not in ("v", "time", "kind", "item")} for x in orig]
    q = st["question"]
    failed = {"role": "builder", "status": "INVALID", "reason": "the last line is not an allowed line: not ok"}
    assert strip == [{"value_points": 5, "value_category": "platform"}, {"limit": "usd"}, {}, failed, {},
                     {"case": 2, "text": q["text"], "key": events.key(2, q["text"])}, {}, {"tier": "Medium"},
                     {"sha": SHA, "by": "owner", "done": "owner: no Live steps line", "repo": "default",
                      "tier": "Medium", "pr": None, "ado": 7, "value_points": 5, "value_category": "platform"}]


def test_an_answer_after_an_unpriced_last_step_writes_ready(tmp_path, monkeypatch):
    cfg, personas, r = flow_start(tmp_path, monkeypatch)
    r.add("spec-checker", "SPEC-CHECK 7: GO").add("builder", "BUILD: READY " + HEAD).add("second-reviewer", CLEAN)
    r.add("reviewer", reply("REVIEW: CLOSE", ONE_DOLLAR, model="fake-model"))  # the reviewer runs last
    machine.run_next(cfg, personas, "7")
    answer(cfg, personas, tmp_path)
    assert machine.run_next(cfg, personas, "7")["status"] == "ready"
    assert [x["kind"] for x in lines(cfg)] == [
        "intake",
        "step_start", "step_end",
        "step_start", "build", "step_end",
        "step_start", "step_end",
        "step_start", "step_end", "wait",
        "answer", "wait_end",
        "ready",
    ]


def test_a_record_that_is_not_a_merge_writes_no_line(tmp_path, monkeypatch):
    cfg, personas, _ = flow_start(tmp_path, monkeypatch)
    assert wb(cfg, personas, "record", "7", "pr", "--number", "5") == 0
    assert [x["kind"] for x in lines(cfg)] == ["intake"]


# AC 3 to 6: wb notify. The clock is a parameter of notify.run; the zone is not UTC, so a UTC clock fails.

CHI = ZoneInfo("America/North_Dakota/Center")
NOTIFY = {"command": [], "page_url": "", "quiet": "22:00-06:30", "digests": ["07:00", "19:00"], "fyi_minutes": 30,
          "remind_hours": 4}
PAGE = "https://pages.example.invalid/wb/"


def at(hour: int, minute: int = 0, day: int = 16) -> dt.datetime:
    """A Monday in November: CST, 6 hours behind UTC. In UTC, as the command line passes it: a run that leaves out
    the zone fails."""
    return dt.datetime(2026, 11, day, hour, minute, tzinfo=CHI).astimezone(dt.timezone.utc)


def stamp(t: dt.datetime) -> str:
    """The "time" of an event line at t, as events.append writes it."""
    return t.isoformat(timespec="seconds").replace("+00:00", "Z")


@pytest.fixture
def nf(tmp_path, monkeypatch):
    """(cfg, the pushes of a fake send) with the first run done at 08:00. An event line gets the time 08:00 unless
    the test gives its time: out of the quiet hours, whatever the hour of the suite."""
    monkeypatch.setattr(events, "_utc", lambda: stamp(at(8)))
    cfg, _ = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
    cfg["notify"] = {**NOTIFY, "command": ["unused"], "page_url": PAGE}
    state.home(cfg).mkdir()
    pushes = []
    monkeypatch.setattr(notify, "send", lambda command, push: pushes.append(push))
    assert notify.run(cfg, at(8)) == (0, 0, 0)
    return cfg, pushes


def item(cfg, item_id="7", status="waiting", case=2, text="Which option?", **extra) -> None:
    st = state.new(item_id)
    st.update(status=status, tier=extra.pop("tier", "Medium"), **extra)
    if status == "waiting":
        st["question"] = {"case": case, "text": text, "run_folder": None}
    state.save(cfg, st)


def wait_line(cfg, item_id="7", case=2, text="Which option?") -> None:
    events.append(cfg, "wait", item_id, case=case, text=text, key=events.key(case, text))


def titles(pushes) -> list[str]:
    return [p["title"] for p in pushes]


def test_needs_you_once_per_item(nf):
    cfg, pushes = nf
    item(cfg)
    wait_line(cfg)
    wait_line(cfg)
    assert notify.run(cfg, at(9)) == (1, 0, 0)
    wait_line(cfg)
    assert notify.run(cfg, at(9, 2)) == (0, 0, 0)
    assert pushes == [{"title": "#7 waits: case 2", "body": "Which option?", "priority": "high", "tags": "warning",
                       "click": PAGE}]
    wait_line(cfg, text="Another question")  # another key of the item
    wait_line(cfg, "8")
    events.append(cfg, "stop", "7")
    events.append(cfg, "stop", "7")
    events.append(cfg, "ready", "7", tier="High")
    notify.run(cfg, at(9, 4))
    assert titles(pushes[1:]) == ["#7 waits: case 2", "#8 waits: case 2", "#7 stopped", "#7 ready for your merge"]
    assert [p["body"] for p in pushes[1:]] == ["Another question", "Which option?", "#7 stopped",
                                               "#7 ready for your merge"]
    assert {(p["priority"], p["tags"]) for p in pushes} == {("high", "warning")}


def test_a_ready_below_high_tier_is_fyi(nf):
    cfg, pushes = nf
    events.append(cfg, "ready", "7", tier="Medium")
    notify.run(cfg, at(9))
    assert [(p["title"], p["body"], p["priority"]) for p in pushes] == [("Workbench: 1 updates", "#7 ready", "low")]


def test_reminder_after_4_hours(nf):
    cfg, pushes = nf
    item(cfg)
    wait_line(cfg)
    notify.run(cfg, at(9))
    for t, n in ((at(12, 59), 1), (at(13), 2), (at(13, 2), 2), (at(17), 2)):
        notify.run(cfg, t)
        assert len(pushes) == n, t
    assert pushes[1] == {**pushes[0], "title": "#7 still waits"}


def test_no_reminder_once_answered_or_merged(nf):
    cfg, pushes = nf
    item(cfg)
    item(cfg, "8", status="ready", tier="High")
    item(cfg, "9", status="ready", tier="High")
    item(cfg, "10")
    wait_line(cfg)
    wait_line(cfg, "10")
    events.append(cfg, "ready", "8", tier="High")
    events.append(cfg, "ready", "9", tier="High")
    notify.run(cfg, at(9))
    st = state.load(cfg, "7")
    st.update(status="running", question=None)  # what wb answer does
    state.save(cfg, st)
    st = state.load(cfg, "8")
    st["records"]["merge"] = {"sha": SHA, "time": "2026-11-16T16:00:00Z", "by": "owner"}
    state.save(cfg, st)
    item(cfg, "10", text="A new question")  # another wait of the item: the first one was answered
    notify.run(cfg, at(13))
    assert titles(pushes) == ["#7 waits: case 2", "#10 waits: case 2", "#8 ready for your merge",
                              "#9 ready for your merge", "#9 still waits"]


def test_a_reminder_due_in_the_quiet_hours_is_dropped(nf):
    cfg, pushes = nf
    item(cfg)
    notify.run(cfg, at(19))  # the 19:00 digest
    wait_line(cfg)
    notify.run(cfg, at(20))
    notify.run(cfg, at(0, 0, day=17))
    notify.run(cfg, at(6, 40, day=17))
    assert titles(pushes) == ["Workbench digest 19:00", "#7 waits: case 2"]


def test_the_quiet_check_is_on_the_due_time_not_the_run_time(nf):
    cfg, pushes = nf
    item(cfg)
    notify.run(cfg, at(19))  # the 19:00 digest
    wait_line(cfg)
    notify.run(cfg, at(20))
    notify.run(cfg, at(6, 40, day=17))  # the first run after the quiet hours: the reminder was due at 00:00
    assert titles(pushes) == ["Workbench digest 19:00", "#7 waits: case 2"]
    item(cfg, "8")
    wait_line(cfg, "8")
    notify.run(cfg, at(13, day=17))
    notify.run(cfg, at(17, day=17))  # due at 17:00, out of the quiet hours
    assert titles(pushes[2:]) == ["#8 waits: case 2", "Workbench digest 07:00", "#8 still waits"]


def test_a_reminder_due_out_of_the_quiet_hours_waits_for_their_end(nf):
    cfg, pushes = nf
    item(cfg)
    wait_line(cfg)
    notify.run(cfg, at(17))  # the push: the reminder is due at 21:00
    notify.run(cfg, at(19))  # the 19:00 digest
    assert notify.run(cfg, at(23)) == (0, 0, 0)  # a late run in the quiet hours sends nothing
    notify.run(cfg, at(6, 30, day=17))
    assert titles(pushes) == ["#7 waits: case 2", "Workbench digest 19:00", "#7 still waits"]


def notify_state(cfg) -> dict:
    return json.loads((state.home(cfg) / notify.STATE).read_text(encoding="utf-8"))


def test_a_queued_fyi_waits_for_the_end_of_the_quiet_hours(nf):
    cfg, pushes = nf
    notify.run(cfg, at(19))  # the 19:00 digest
    events.append(cfg, "build", "7")
    assert notify.run(cfg, at(23)) == (0, 0, 0)
    assert notify_state(cfg)["fyi"] == ["#7 build"]  # still pending
    notify.run(cfg, at(6, 30, day=17))
    assert titles(pushes) == ["Workbench digest 19:00", "Workbench: 1 updates"]
    assert pushes[-1]["body"] == "#7 build"


def test_a_missed_digest_waits_for_the_end_of_the_quiet_hours(nf):
    cfg, pushes = nf
    assert notify.run(cfg, at(23)) == (0, 0, 0)  # the 19:00 slot passed with no run
    assert notify_state(cfg)["digest_last"] == at(7).astimezone(CHI).isoformat()  # still pending
    notify.run(cfg, at(6, 30, day=17))
    notify.run(cfg, at(6, 32, day=17))
    assert titles(pushes) == ["Workbench digest 19:00"]


def test_every_send_path_is_quiet_at_23_00(nf):
    """Each path that sends is due at 23:00: a wait, a stop, a High tier ready, a reminder, an FYI, a digest. A new
    path that skips the quiet check of push fails here."""
    cfg, pushes = nf
    item(cfg)
    wait_line(cfg)
    notify.run(cfg, at(17))  # the push of #7: its reminder is due at 21:00; no run at 19:00
    events.append(cfg, "build", "11")
    for kind, item_id, extra in (("wait", "8", {"case": 1, "text": "Go?", "key": "k"}), ("stop", "9", {}),
                                 ("ready", "10", {"tier": "High"})):
        events.append(cfg, kind, item_id, time=stamp(at(21)), **extra)  # out of the quiet hours: the run time holds
    assert titles(pushes) == ["#7 waits: case 2"]
    assert notify.run(cfg, at(23)) == (0, 3, 0)
    assert titles(pushes) == ["#7 waits: case 2"]
    notify.run(cfg, at(6, 30, day=17))  # each deferred send goes out once the quiet hours end
    assert titles(pushes[1:]) == ["#7 still waits", "Workbench: 1 updates", "Workbench digest 19:00"]
    assert "Waiting for you: 4 (#" "10, #7, #8, #9)" in pushes[-1]["body"]


def test_fyi_at_most_1_each_30_minutes(nf):
    cfg, pushes = nf
    for t, kind in ((at(9), "intake"), (at(9, 10), "build"), (at(9, 29), "merge")):
        events.append(cfg, kind, "7")
        notify.run(cfg, t)
    assert len(pushes) == 1
    notify.run(cfg, at(9, 30))
    assert pushes == [{"title": "Workbench: 1 updates", "body": "#7 intake", "priority": "low", "tags": "workbench",
                       "click": PAGE},
                      {"title": "Workbench: 2 updates", "body": "#7 build\n#7 merge", "priority": "low",
                       "tags": "workbench", "click": PAGE}]


def test_fyi_lists_20_lines_then_the_rest_as_a_count(nf):
    cfg, pushes = nf
    for n in range(25):
        events.append(cfg, "build", f"i{n}")
    notify.run(cfg, at(9))
    (p,) = pushes
    assert p["title"] == "Workbench: 25 updates"
    assert p["body"].split("\n") == [f"#i{n} build" for n in range(20)] + ["and 5 more"]


def test_quiet_hours_hold_until_the_digest(nf):
    cfg, pushes = nf
    notify.run(cfg, at(19))  # the 19:00 digest
    item(cfg, "7")
    item(cfg, "8")
    item(cfg, "9")
    wait_line(cfg, "7")
    notify.run(cfg, at(21, 59))  # 03:59 UTC: in the quiet hours by a UTC clock
    wait_line(cfg, "8")
    assert notify.run(cfg, at(22)) == (0, 1, 0)
    wait_line(cfg, "9")
    assert notify.run(cfg, at(23)) == (0, 1, 0)
    assert notify.run(cfg, at(2, 0, day=17)) == (0, 0, 0)  # the reminder of #7, due in the quiet hours, is dropped
    assert notify.run(cfg, at(6, 59, day=17)) == (0, 0, 0)  # 12:59 UTC: after a 07:00 slot by a UTC clock
    assert notify.run(cfg, at(7, 0, day=17)) == (1, 0, 0)
    for minute in (2, 4):
        notify.run(cfg, at(7, minute, day=17))
        wait_line(cfg, "9")
    assert titles(pushes) == ["Workbench digest 19:00", "#7 waits: case 2", "Workbench digest 07:00"]
    assert "Waiting for you: 3 (#" "7, #8, #9)" in pushes[-1]["body"]


def test_the_hold_is_on_the_event_time_not_the_run_time(nf):
    cfg, pushes = nf
    notify.run(cfg, at(19))  # the 19:00 digest
    events.append(cfg, "wait", "7", case=2, text="Which option?", key="k", time=stamp(at(23)))
    events.append(cfg, "stop", "9", time="0001-01-01T00:00:00+05:00")  # out of range: the run time decides
    assert notify.run(cfg, at(6, 40, day=17)) == (1, 1, 0)  # the first run after the quiet hours
    notify.run(cfg, at(7, 0, day=17))
    assert titles(pushes) == ["Workbench digest 19:00", "#9 stopped", "Workbench digest 07:00"]
    assert "Waiting for you: 1 (#" "7)" in pushes[-1]["body"]


def test_the_quiet_hours_end_at_06_30(nf):
    cfg, pushes = nf
    wait_line(cfg, "7")
    assert notify.run(cfg, at(6, 29, day=17)) == (0, 1, 0)  # the 19:00 digest of the 16th waits too
    wait_line(cfg, "8")
    assert notify.run(cfg, at(6, 30, day=17)) == (2, 0, 0)
    assert titles(pushes) == ["#8 waits: case 2", "Workbench digest 19:00"]


def test_a_quiet_window_inside_1_day(nf):
    cfg, pushes = nf
    cfg["notify"]["quiet"] = "09:00-10:00"
    for minute, item_id in ((8 * 60 + 59, "7"), (9 * 60, "8"), (9 * 60 + 59, "9"), (10 * 60, "10")):
        wait_line(cfg, item_id)
        notify.run(cfg, at(minute // 60, minute % 60))
    assert titles(pushes) == ["#7 waits: case 2", "#10 waits: case 2"]


def test_a_held_item_that_no_longer_waits_is_still_named(nf):
    cfg, pushes = nf
    notify.run(cfg, at(19))
    events.append(cfg, "ready", "8", tier="High")
    assert notify.run(cfg, at(23)) == (0, 1, 0)
    notify.run(cfg, at(7, 0, day=17))
    assert "Waiting for you: 1 (#" "8)" in pushes[-1]["body"]
    notify.run(cfg, at(19, 0, day=17))  # the digest marked it sent
    assert "Waiting for you: 0\n" in pushes[-1]["body"]


def counters(cfg, item_id: str, steps: list[tuple]) -> None:
    """Steps with a counters.json each: (end, usd)."""
    st = state.load(cfg, item_id)
    for n, (end, usd) in enumerate(steps, 1):
        folder = state.item_dir(cfg, item_id) / "runs" / f"{n:03d}"
        folder.mkdir(parents=True)
        (folder / "counters.json").write_text(json.dumps({"end": end, "usd": usd}), encoding="utf-8")
        st["steps"].append({"n": n, "run_folder": str(folder)})
    state.save(cfg, st)


def test_digest_counts(nf):
    cfg, pushes = nf
    item(cfg, "a", status="running")
    item(cfg, "b", status="running")
    item(cfg, "c")
    item(cfg, "d", case=1)
    item(cfg, "e", status="ready")
    # today in Central time: 06:00Z of the 16th is 00:00 CST; 05:59Z is the 15th
    counters(cfg, "a", [("2026-11-16T06:00:00Z", 1.25), ("2026-11-16T05:59:59Z", 100.0)])
    counters(cfg, "e", [("2026-11-17T05:59:59Z", 2.5), (None, 9.0), ("2026-11-16T12:00:00Z", "unpriced")])
    for n in range(2):
        events.append(cfg, "merge", "e", sha=SHA, by="owner")
    notify.run(cfg, at(18, 59))
    notify.run(cfg, at(19))
    assert pushes[-1] == {"title": "Workbench digest 19:00", "priority": "default", "tags": "workbench",
                          "click": PAGE,
                          "body": "Building: 2\nWaiting for you: 2 (#c, #d)\nMerged since the last digest: 2\n"
                                  "Merged but not live: not known\nStep spend today: $3.75\n"
                                  "Tokens today: input 0, output 0, cache-read 0, cache-write 0"}
    notify.run(cfg, at(7, 0, day=17))
    assert "Merged since the last digest: 0" in pushes[-1]["body"]


def test_digest_with_no_events(nf):
    cfg, pushes = nf
    assert notify.run(cfg, at(18, 59)) == (0, 0, 0)
    assert notify.run(cfg, at(19)) == (1, 0, 0)
    assert notify.run(cfg, at(19, 2)) == (0, 0, 0)
    assert pushes == [{"title": "Workbench digest 19:00", "priority": "default", "tags": "workbench", "click": PAGE,
                       "body": "Building: 0\nWaiting for you: 0\nMerged since the last digest: 0\n"
                               "Merged but not live: not known\nStep spend today: $0.00\n"
                               "Tokens today: input 0, output 0, cache-read 0, cache-write 0"}]


def test_a_missed_slot_goes_once_late(nf):
    cfg, pushes = nf
    notify.run(cfg, at(8, 0, day=17))  # the 19:00 and the 07:00 slots passed with no run
    notify.run(cfg, at(8, 2, day=17))
    assert titles(pushes) == ["Workbench digest 07:00"]


def test_the_first_run_starts_at_the_end(tmp_path, monkeypatch):
    monkeypatch.setattr(events, "_utc", lambda: stamp(at(19, 31)))
    cfg, _ = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
    cfg["notify"] = {**NOTIFY, "command": ["unused"]}
    state.home(cfg).mkdir()
    pushes = []
    monkeypatch.setattr(notify, "send", lambda command, push: pushes.append(push))
    wait_line(cfg)
    assert notify.run(cfg, at(19, 30)) == (0, 0, 0)  # the 19:00 slot passed before the first run
    events.append(cfg, "stop", "7")
    notify.run(cfg, at(19, 32))
    assert pushes == [{"title": "#7 stopped", "body": "#7 stopped", "priority": "high", "tags": "warning",
                       "click": None}]


CHILD = """
import json, sys
push = json.loads(sys.stdin.read())
if "#8" in push["title"] and len(sys.argv) > 1:
    sys.exit(3)
with open(sys.argv[0] + ".out", "a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "push": push}) + "\\n")
"""


@pytest.fixture
def real(tmp_path, monkeypatch):
    """(cfg, the child script, its records): notify.command runs a real child. The clock of each run is 09:00, out
    of the quiet hours and between the digest slots, whatever the hour of the suite, and so is each event line."""
    monkeypatch.setattr(notify, "clock", lambda: at(9))
    monkeypatch.setattr(events, "_utc", lambda: stamp(at(9)))
    cfg, _ = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
    child = tmp_path / "child.py"
    child.write_text(CHILD, encoding="utf-8")
    cfg["notify"] = {**NOTIFY, "command": [sys.executable, str(child)]}
    state.home(cfg).mkdir()
    assert notify.run(cfg) == (0, 0, 0)

    def records():
        out = tmp_path / "child.py.out"
        return [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()] if out.exists() else []
    return cfg, child, records


def wb_notify(cfg, capsys) -> tuple[int, list[str]]:
    code = main(["notify"], cfg=cfg, personas={"roles": {}})
    return code, capsys.readouterr().out.splitlines()


def test_send_failure_keeps_the_cursor(real, capsys):
    cfg, child, records = real
    cfg["notify"]["command"] = [sys.executable, str(child), "fail on #8"]
    for item_id in ("7", "8", "9"):
        wait_line(cfg, item_id)
    assert wb_notify(cfg, capsys) == (1, ["WB: NOTIFY FAIL the command exited 3"])
    assert [r["push"]["title"] for r in records()] == ["#7 waits: case 2"]
    cfg["notify"]["command"] = [sys.executable, str(child)]
    assert wb_notify(cfg, capsys) == (0, ["WB: NOTIFY sent=2 held=0 skipped=0"])
    assert [r["push"]["title"] for r in records()] == ["#7 waits: case 2", "#8 waits: case 2", "#9 waits: case 2"]


def test_a_command_that_does_not_start_fails(real, capsys, tmp_path):
    cfg, _, _ = real
    cfg["notify"]["command"] = [str(tmp_path / "no-such-command")]
    wait_line(cfg)
    assert wb_notify(cfg, capsys) == (1, ["WB: NOTIFY FAIL the command did not start (FileNotFoundError)"])


def test_half_line_waits(real, capsys):
    cfg, _, records = real
    log = state.home(cfg) / events.FILE
    wait_line(cfg)
    whole = log.read_bytes()
    log.write_bytes(whole[:-10])
    assert wb_notify(cfg, capsys) == (0, ["WB: NOTIFY sent=0 held=0 skipped=0"])
    log.write_bytes(whole)
    assert wb_notify(cfg, capsys) == (0, ["WB: NOTIFY sent=1 held=0 skipped=0"])
    assert len(records()) == 1


def test_a_bad_line_is_skipped_and_counted(real, capsys):
    cfg, _, records = real
    with (state.home(cfg) / events.FILE).open("ab") as f:
        f.write(b'not json\n["a list"]\n{"kind": "wait"}\n')
    wait_line(cfg)
    assert wb_notify(cfg, capsys) == (0, ["WB: NOTIFY sent=1 held=0 skipped=3"])
    assert wb_notify(cfg, capsys) == (0, ["WB: NOTIFY sent=0 held=0 skipped=0"])


def test_busy(real, capsys):
    cfg, _, records = real
    wait_line(cfg)
    fd = os.open(state.home(cfg) / "notify.flock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        state.lock_fd(fd)
        assert wb_notify(cfg, capsys) == (0, ["WB: NOTIFY BUSY"])
        assert records() == []
    finally:
        state.unlock_fd(fd)
        os.close(fd)
    assert wb_notify(cfg, capsys) == (0, ["WB: NOTIFY sent=1 held=0 skipped=0"])


def test_stdin_not_argv(real):
    cfg, child, records = real
    events.append(cfg, "wait", "7", case=2, text="a 'quoted' $(text)", key="k")
    assert notify.run(cfg) == (1, 0, 0)
    assert records() == [{"argv": [], "push": {"title": "#7 waits: case 2", "body": "a 'quoted' $(text)",
                                               "priority": "high", "tags": "warning", "click": None}}]


def test_the_command_line_holds_a_wait_in_the_quiet_hours(real, capsys, monkeypatch):
    cfg, _, records = real
    monkeypatch.setattr(notify, "clock", lambda: at(23))
    wait_line(cfg)
    assert wb_notify(cfg, capsys) == (0, ["WB: NOTIFY sent=0 held=1 skipped=0"])
    assert records() == []  # the 19:00 slot passed since the first run at 09:00: it waits for the end of the quiet hours
    monkeypatch.setattr(notify, "clock", lambda: at(6, 30, day=17))
    assert wb_notify(cfg, capsys) == (0, ["WB: NOTIFY sent=1 held=0 skipped=0"])
    (digest,) = records()  # the wait has no push of its own
    assert digest["push"]["title"] == "Workbench digest 19:00" and "Waiting for you: 1 (#" "7)" in digest["push"]["body"]


# AC 7: the config

PRIVATE = "https://" + "private-pages" + ".example.invalid"  # pieces: the value must never show


@pytest.mark.parametrize("key,value", [
    ("command", []), ("command", "a string"), ("command", [""]), ("command", None),
    ("page_url", PRIVATE + "/wb"), ("page_url", PRIVATE.replace("https", "http") + "/wb/"), ("page_url", None),
    ("page_url", PRIVATE + "/wb/?q=1"),
    ("quiet", "22:00"), ("quiet", "24:00-06:30"), ("digests", []), ("digests", ["7:00"]), ("digests", "07:00"),
    ("fyi_minutes", 0), ("fyi_minutes", "30"), ("fyi_minutes", True), ("remind_hours", -1),
    ("remind_hours", float("inf"))])
def test_bad_config_exits_2(tmp_path, capsys, key, value):
    cfg, _ = make_cfg(tmp_path)
    cfg["notify"] = {**NOTIFY, "command": ["unused"], "page_url": PRIVATE + "/wb/", key: value}
    assert main(["notify"], cfg=cfg, personas={"roles": {}}) == 2
    out, err = capsys.readouterr()
    assert out == "" and err.startswith(f"wb: notify.{key} must be") and "private-pages" not in err
    assert not state.home(cfg).exists()  # no lock and no state before the check


def test_no_notify_table_exits_2(tmp_path, capsys):
    cfg, _ = make_cfg(tmp_path)
    cfg.pop("notify", None)
    assert main(["notify"], cfg=cfg, personas={"roles": {}}) == 2
    assert capsys.readouterr().err == "wb: notify.command must be a list of 1 or more strings\n"


def test_the_example_config_is_a_usage_error_only_for_notify(tmp_path, capsys):
    cfg, _ = make_cfg(tmp_path)
    assert cfg["notify"]["command"] == []
    assert main(["status"], cfg=cfg, personas={"roles": {}}) == 0
    assert main(["notify"], cfg=cfg, personas={"roles": {}}) == 2


# with pester.enabled, wb pester pushes the waits


def test_with_pester_enabled_notify_sends_no_wait(nf):
    cfg, pushes = nf
    cfg["pester"] = {**cfg["pester"], "enabled": True}
    assert pester.run(cfg, at(8, 30)) == (0, 0)  # its first run: from here pester pushes the waits
    item(cfg)
    item(cfg, "8", status="ready", tier="High")
    wait_line(cfg)
    events.append(cfg, "ready", "8", tier="High")
    events.append(cfg, "stop", "9")
    events.append(cfg, "build", "10")
    assert notify.run(cfg, at(9)) == (2, 0, 0)
    assert titles(pushes) == ["#9 stopped", "Workbench: 1 updates"] and pushes[1]["body"] == "#10 build"
    notify.run(cfg, at(13))  # no reminder of the wait or the ready
    notify.run(cfg, at(19))
    assert titles(pushes[2:]) == ["Workbench digest 19:00"] and "Waiting for you: 1 (#" "7)" in pushes[-1]["body"]
    assert set(notify_state(cfg)["sent"]) == {"9|stop"}


def test_the_lines_before_the_first_pester_run_stay_with_notify(nf):
    cfg, pushes = nf
    cfg["pester"] = {**cfg["pester"], "enabled": True}
    item(cfg)
    wait_line(cfg)  # before pester runs: notify reads it after, and still pushes it
    pester.run(cfg, at(8, 30))
    item(cfg, "8")
    wait_line(cfg, "8")
    notify.run(cfg, at(9))
    assert titles(pushes) == ["#7 waits: case 2"]


def test_a_bad_pester_table_stops_notify_when_enabled(nf, capsys):
    cfg, _ = nf
    cfg["pester"] = {"enabled": True, "quiet": "23:00"}
    assert main(["notify"], cfg=cfg, personas={"roles": {}}) == 2
    assert capsys.readouterr().err == 'wb: pester.quiet must be "HH:MM-HH:MM"\n'


# step_start, step_end, answer, rework and escaped_defect give no FYI line


def test_step_answer_rework_and_defect_events_give_no_fyi_line(nf):
    cfg, pushes = nf
    events.append(cfg, "step_start", "7", step=1, stage="build", role="builder", runner="fake-builder")
    events.append(cfg, "step_end", "7", step=1, stage="build", role="builder", runner="fake-builder",
                  status="OK", seconds=1.2, usd=0.5)
    events.append(cfg, "answer", "7", by="owner", case=2, key="0123456789abcdef", minutes=5)
    events.append(cfg, "rework", "7", by="main", round=1)
    events.append(cfg, "escaped_defect", "7", source="6", note="missed edge")
    assert notify.run(cfg, at(9)) == (0, 0, 0)
    assert pushes == [] and notify_state(cfg)["fyi"] == []

    events.append(cfg, "step_start", "7", step=2, stage="review", role="reviewer", runner="fake-reviewer")
    events.append(cfg, "step_end", "7", step=2, stage="review", role="reviewer", runner="fake-reviewer",
                  status="OK", seconds=1.0, usd=0.2)
    events.append(cfg, "answer", "7", by="main", case=2, key="fedcba9876543210", minutes=3)
    events.append(cfg, "rework", "7", by="owner", round=2)
    events.append(cfg, "escaped_defect", "7", source="6", note="another edge")
    events.append(cfg, "merge", "7", sha=SHA, by="main")
    assert notify.run(cfg, at(9, 2)) == (1, 0, 0)
    assert [(p["title"], p["body"]) for p in pushes] == [("Workbench: 1 updates", "#7 merge")]


# thousands separators in the digest and the "Tokens today" line


def test_digest_separators(nf, monkeypatch):
    """AC 4: digest counts and spend use thousands separators; item ids stay plain."""
    cfg, _ = nf
    item(cfg, "1234", status="waiting")
    counters(cfg, "1234", [("2026-11-16T12:00:00Z", 1234.56)])
    conf = notify.settings(cfg)
    local = at(19).astimezone(conf["zone"])
    ns = {"held": [f"h{n}" for n in range(1000)], "merged": 1234}
    body = notify.digest(cfg, conf, ns, local)
    lines = body.splitlines()
    assert lines[0] == "Building: 0"
    assert lines[1].startswith("Waiting for you: 1,001 (#" "1234, ")
    assert lines[2] == "Merged since the last digest: 1,234"
    assert lines[3] == "Merged but not live: not known"
    assert lines[4] == "Step spend today: $1,234.56"
    running = [{"id": f"r{n}", "status": "running", "_counters": []} for n in range(1000)]
    monkeypatch.setattr(notify.pages, "read_items", lambda home: (running, 0))
    assert notify.digest(cfg, conf, {"held": [], "merged": 0}, local).splitlines()[0] == "Building: 1,000"


def _step_counters(cfg, item_id: str, steps: list[dict]) -> None:
    st = state.load(cfg, item_id)
    for n, data in enumerate(steps, len(st["steps"]) + 1):
        folder = state.item_dir(cfg, item_id) / "runs" / f"{n:03d}"
        folder.mkdir(parents=True)
        (folder / "counters.json").write_text(json.dumps(data), encoding="utf-8")
        st["steps"].append({"n": n, "run_folder": str(folder)})
    state.save(cfg, st)


def test_digest_tokens_today(nf, capsys):
    """AC 5: digest ends with today's step token totals in pages.time_zone; yesterday, bad numbers and sessions excluded."""
    cfg, pushes = nf
    item(cfg, "a", status="running")
    item(cfg, "b", status="ready")
    # today in Central time (2026-11-16): [06:00Z on 16th, 05:59:59Z on 17th]; 05:59:59Z on 16th is yesterday
    _step_counters(cfg, "a", [
        {"end": "2026-11-16T06:00:00Z", "usd": 1.0, "input_tokens": 1000000, "output_tokens": 80000,
         "cache_read_tokens": 12000000, "cache_write_tokens": 300000},
        {"end": "2026-11-16T05:59:59Z", "usd": 9.0, "input_tokens": 9999999, "output_tokens": 9999999,
         "cache_read_tokens": 9999999, "cache_write_tokens": 9999999},  # yesterday
    ])
    _step_counters(cfg, "b", [
        {"end": "2026-11-17T05:59:59Z", "usd": 2.0, "input_tokens": 234567, "output_tokens": 9012,
         "cache_read_tokens": 345678, "cache_write_tokens": 45678},
        {"end": "2026-11-16T12:00:00Z", "input_tokens": "bad", "output_tokens": True,
         "cache_read_tokens": None},  # bad/missing numbers count as 0
    ])
    # a registered session record today must NOT be included
    sess_file = state.home(cfg).parent / "token-sessions.jsonl"
    cfg["tokens"]["sessions_file"] = str(sess_file)
    sess_file.write_text(json.dumps({
        "sessionId": "S1", "timestamp": "2026-11-16T12:00:00Z", "id": "m1", "model": "m", "batch": "b",
        "role": "main", "input_tokens": 500000, "output_tokens": 500000, "cache_read_input_tokens": 500000,
        "cache_creation_input_tokens": 500000, "usd": 5.0}) + "\n", encoding="utf-8")
    notify.run(cfg, at(19))
    lines = pushes[-1]["body"].splitlines()
    assert lines[-2] == "Step spend today: $3.00"
    assert lines[-1] == "Tokens today: input 1,234,567, output 89,012, cache-read 12,345,678, cache-write 345,678"
    assert capsys.readouterr().err == ""
    # custom valid notify.tokens_line
    cfg["notify"]["tokens_line"] = "In {input} / Out {output} / CR {cache_read} / CW {cache_write}"
    conf = notify.settings(cfg)
    custom = notify.digest(cfg, conf, {"held": [], "merged": 0}, at(19).astimezone(conf["zone"])).splitlines()
    assert custom[-1] == "In 1,234,567 / Out 89,012 / CR 12,345,678 / CW 345,678"
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("bad", [
    "x {input}",
    "Tokens: {input} {output} {cache_read} {cache_write} {extra}",
    "",
    "   ",
    "a {input}\n{output} {cache_read} {cache_write}",
    "a {input}\r{output} {cache_read} {cache_write}",
    "{input:d} {output} {cache_read} {cache_write}",
    "{input:{output}} {output} {cache_read} {cache_write}",
    123,
])
def test_digest_bad_tokens_line(nf, capsys, bad):
    """AC 5: a bad notify.tokens_line warns on stderr and uses the default."""
    cfg, _ = nf
    item(cfg, "a", status="running")
    _step_counters(cfg, "a", [{"end": "2026-11-16T12:00:00Z", "input_tokens": 1234, "output_tokens": 56,
                               "cache_read_tokens": 7890, "cache_write_tokens": 0}])
    cfg["notify"]["tokens_line"] = bad
    conf = notify.settings(cfg)
    body = notify.digest(cfg, conf, {"held": [], "merged": 0}, at(19).astimezone(conf["zone"]))
    assert body.splitlines()[-1] == "Tokens today: input 1,234, output 56, cache-read 7,890, cache-write 0"
    assert capsys.readouterr().err == (
        "wb: notify.tokens_line needs exactly the placeholders of its default: the default is used\n")
