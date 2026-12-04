"""`wb pester`, the pushes while an item waits, the quiet hours, Snooze and Ack, the pile-up and the
response log."""

from __future__ import annotations

import datetime as dt
import json
import os
from zoneinfo import ZoneInfo

import pytest

from wb import events, notify, pester, state
from wb.cli import main
from wb_fakes import make_cfg

CHI = ZoneInfo("America/North_Dakota/Center")
PAGE = "https://pages.example.invalid/wb/"


def at(hour: int, minute: int = 0, day: int = 16) -> dt.datetime:
    """A Monday in November in Central time (CST, 6 hours behind UTC), in UTC as the command line passes it."""
    return dt.datetime(2026, 11, day, hour, minute, tzinfo=CHI).astimezone(dt.timezone.utc)


T0 = at(9)


def mins(n: int) -> dt.datetime:
    return T0 + dt.timedelta(minutes=n)


def stamp(t: dt.datetime) -> str:
    return t.isoformat(timespec="seconds").replace("+00:00", "Z")


@pytest.fixture
def pf(tmp_path, monkeypatch):
    """(cfg, the pushes of a fake send) with the first run done at 08:00."""
    cfg, _ = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
    cfg["notify"] = {**cfg["notify"], "command": ["unused"], "page_url": PAGE}
    cfg["pester"] = {**cfg["pester"], "enabled": True}
    state.home(cfg).mkdir()
    pushes = []
    monkeypatch.setattr(notify, "send", lambda command, push: pushes.append(push))
    assert pester.run(cfg, at(8)) == (0, 0)
    return cfg, pushes


def item(cfg, item_id="7", status="waiting", case=2, text="Which option?", **extra) -> None:
    st = state.new(item_id)
    st.update(status=status, tier=extra.pop("tier", "Medium"))
    if status == "waiting":
        st["question"] = {"case": case, "text": text, "run_folder": None, **extra}
    state.save(cfg, st)


def wait(cfg, t, item_id="7", case=2, text="Which option?", **extra) -> None:
    """An item that waits, and its wait line at t."""
    item(cfg, item_id, case=case, text=text, **extra)
    events.append(cfg, "wait", item_id, case=case, text=text, key=events.key(case, text), time=stamp(t))


def ready(cfg, t, item_id="7") -> None:
    item(cfg, item_id, status="ready", tier="High")
    events.append(cfg, "ready", item_id, tier="High", time=stamp(t))


def answer(cfg, item_id="7") -> None:
    st = state.load(cfg, item_id)
    st.update(status="running", question=None)  # what wb answer does
    state.save(cfg, st)


def pester_state(cfg) -> dict:
    return json.loads((state.home(cfg) / pester.STATE).read_text(encoding="utf-8"))


def levels(pushes) -> list[str]:
    return [p["priority"] for p in pushes]


# AC 1: detect and escalate


@pytest.mark.parametrize("kind", ["case 2", "case 3", "spec check", "In Review"])
def test_each_kind_of_wait_pushes_in_1_run(pf, kind):
    cfg, pushes = pf
    if kind == "In Review":
        ready(cfg, T0)
    else:
        wait(cfg, T0, case=3 if kind == "case 3" else 2, **({"spec_questions": True} if kind == "spec check" else {}))
    assert pester.run(cfg, mins(1)) == (1, 0)
    what = "In Review" if kind == "In Review" else f"case {3 if kind == 'case 3' else 2}"
    assert pushes == [{"title": "Workbench: 1 waiting", "body": f"#7 {what}, 1 min", "priority": "default",
                       "tags": "warning", "click": PAGE + "waits.html"}]
    assert pester.run(cfg, mins(2)) == (0, 0)


def test_the_level_rises_at_0_30_90_and_150_minutes(pf):
    cfg, pushes = pf
    wait(cfg, T0)
    for n, count in ((0, 1), (29, 1), (30, 2), (89, 2), (90, 3), (149, 3), (150, 4)):
        pester.run(cfg, mins(n))
        assert len(pushes) == count, n
    assert levels(pushes) == ["default", "high", "max", "max"]
    assert pushes[-1]["body"] == "#7 case 2, 2 h 30 min"


def test_2_due_waits_go_in_1_push_oldest_first(pf):
    cfg, pushes = pf
    wait(cfg, mins(-50), "8", case=4, text="Rework rounds are used")
    wait(cfg, mins(-70), "7")
    assert pester.run(cfg, T0) == (1, 0)
    assert [(p["title"], p["body"]) for p in pushes] == [("Workbench: 2 waiting",
                                                         "#7 case 2, 1 h 10 min\n#8 case 4, 50 min")]


def test_a_new_wait_goes_at_once_and_a_repeat_waits_30_minutes_after_the_last_push(pf):
    cfg, pushes = pf
    wait(cfg, T0)
    pester.run(cfg, T0)
    wait(cfg, mins(10), "8")
    assert pester.run(cfg, mins(10)) == (1, 0)
    assert pushes[-1]["body"] == "#8 case 2, 0 min"
    assert pester.run(cfg, mins(30)) == (0, 0)  # #7 is due, but the last push was 20 minutes ago
    assert pester.run(cfg, mins(40)) == (1, 0)
    assert pushes[-1]["body"] == "#7 case 2, 40 min\n#8 case 2, 30 min"
    assert levels(pushes) == ["default", "default", "high"]


def test_the_highest_level_of_the_due_waits(pf):
    cfg, pushes = pf
    wait(cfg, T0)
    for n in (0, 30, 90):
        pester.run(cfg, mins(n))
    wait(cfg, mins(150), "8")
    pester.run(cfg, mins(150))  # #7 at its fourth push, #8 at its first
    assert pushes[-1]["body"] == "#7 case 2, 2 h 30 min\n#8 case 2, 0 min" and levels(pushes)[-1] == "max"


def test_an_answered_wait_gets_no_repeat(pf):
    cfg, pushes = pf
    wait(cfg, T0)
    ready(cfg, T0, "8")
    pester.run(cfg, T0)
    answer(cfg)
    st = state.load(cfg, "8")
    st["records"]["merge"] = {"sha": "0" * 40, "time": stamp(mins(5)), "by": "owner"}
    state.save(cfg, st)
    for n in (30, 90, 150):
        assert pester.run(cfg, mins(n)) == (0, 0)
    assert len(pushes) == 1 and pester_state(cfg)["waits"] == {}


def test_a_first_run_on_old_lines_pushes_none(tmp_path, monkeypatch):
    cfg, _ = make_cfg(tmp_path)
    cfg["notify"] = {**cfg["notify"], "command": ["unused"]}
    cfg["pester"] = {**cfg["pester"], "enabled": True}
    state.home(cfg).mkdir()
    pushes = []
    monkeypatch.setattr(notify, "send", lambda command, push: pushes.append(push))
    wait(cfg, T0)
    ready(cfg, T0, "8")
    assert pester.run(cfg, mins(1)) == (0, 0)
    assert pester_state(cfg)["offset"] == (state.home(cfg) / events.FILE).stat().st_size
    assert pester.run(cfg, mins(2)) == (0, 0)
    wait(cfg, mins(3), "9")
    assert pester.run(cfg, mins(3)) == (1, 0)
    assert pushes == [{"title": "Workbench: 1 waiting", "body": "#9 case 2, 0 min", "priority": "default",
                       "tags": "warning", "click": None}]  # no notify.page_url: no click


def wb_pester(cfg, capsys) -> tuple[int, list[str]]:
    code = main(["pester"], cfg=cfg, personas={"roles": {}})
    return code, capsys.readouterr().out.splitlines()


def test_a_failed_send_saves_nothing(pf, capsys, monkeypatch):
    cfg, pushes = pf
    wait(cfg, T0)
    monkeypatch.setattr(pester, "clock", lambda: T0)
    before = (state.home(cfg) / pester.STATE).read_bytes()
    monkeypatch.setattr(notify, "send", lambda command, push: "the command exited 3")
    assert wb_pester(cfg, capsys) == (1, ["WB: PESTER FAIL the command exited 3"])
    assert (state.home(cfg) / pester.STATE).read_bytes() == before
    monkeypatch.setattr(notify, "send", lambda command, push: pushes.append(push))
    assert wb_pester(cfg, capsys) == (0, ["WB: PESTER sent=1 held=0"])


def test_busy_and_off(pf, capsys, monkeypatch):
    cfg, pushes = pf
    wait(cfg, T0)
    monkeypatch.setattr(pester, "clock", lambda: T0)
    fd = os.open(state.home(cfg) / "pester.flock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        state.lock_fd(fd)
        assert wb_pester(cfg, capsys) == (0, ["WB: PESTER BUSY"])
    finally:
        state.unlock_fd(fd)
        os.close(fd)
    cfg["pester"]["enabled"] = False
    assert wb_pester(cfg, capsys) == (0, ["WB: PESTER OFF"])
    assert pushes == []


@pytest.mark.parametrize("value", [None, "true", 1])
def test_a_bad_enabled_exits_2(pf, capsys, value):
    cfg, _ = pf
    cfg["pester"]["enabled"] = value
    assert main(["pester"], cfg=cfg, personas={"roles": {}}) == 2
    assert capsys.readouterr().err == "wb: pester.enabled must be true or false\n"


# AC 2: the quiet hours, 23:00-06:00 in pages.time_zone; the clock is UTC


def test_a_new_wait_in_the_quiet_hours_pushes_at_default(pf):
    cfg, pushes = pf
    wait(cfg, at(23, 30))
    assert pester.run(cfg, at(23, 30)) == (1, 0)
    assert levels(pushes) == ["default"]


def test_a_repeat_due_at_01_00_goes_once_at_06_00(pf):
    cfg, pushes = pf
    wait(cfg, at(0, 30, day=17))
    pester.run(cfg, at(0, 30, day=17))
    for t, counts in ((at(1, 0, day=17), (0, 1)), (at(5, 58, day=17), (0, 1)), (at(6, 0, day=17), (1, 0)),
                      (at(6, 5, day=17), (0, 0)), (at(6, 59, day=17), (0, 0))):
        assert pester.run(cfg, t) == counts, t
    assert levels(pushes) == ["default", "high"]
    assert pester.run(cfg, at(7, 0, day=17)) == (1, 0)  # hourly after the push at 06:00


def test_a_held_repeat_of_a_wait_answered_in_the_quiet_hours_never_goes(pf):
    cfg, pushes = pf
    wait(cfg, at(0, 30, day=17))
    pester.run(cfg, at(0, 30, day=17))
    assert pester.run(cfg, at(1, 0, day=17)) == (0, 1)
    answer(cfg)
    assert pester.run(cfg, at(6, 0, day=17)) == (0, 0)
    assert len(pushes) == 1


def test_a_quiet_window_inside_1_day(pf):
    cfg, pushes = pf
    cfg["pester"]["quiet"] = "12:00-14:00"
    wait(cfg, at(11, 50))
    for t, counts in ((at(11, 50), (1, 0)), (at(12, 20), (0, 1)), (at(13, 59), (0, 1)), (at(14), (1, 0))):
        assert pester.run(cfg, t) == counts, t
    assert pester.run(cfg, at(14, 59)) == (0, 0)
    assert pester.run(cfg, at(23, 30)) == (1, 0)  # out of this window: the repeat due at 15:00 goes
    assert levels(pushes) == ["default", "high", "max"]


@pytest.mark.parametrize("value", [None, "23:00", "24:00-06:00", "23:00-6:00"])
def test_a_bad_quiet_exits_2(pf, capsys, value):
    cfg, _ = pf
    cfg["pester"]["quiet"] = value
    assert main(["pester"], cfg=cfg, personas={"roles": {}}) == 2
    assert capsys.readouterr().err == 'wb: pester.quiet must be "HH:MM-HH:MM"\n'


# AC 3: Snooze and Ack, the event lines of wb pull-answers


def act(cfg, kind, t, item_id="7", ref=None) -> None:
    events.append(cfg, kind, item_id, ref=ref or events.key(2, "Which option?"), time=stamp(t))


def test_snooze_holds_repeats_60_minutes(pf):
    cfg, pushes = pf
    wait(cfg, T0)
    pester.run(cfg, T0)
    act(cfg, "snooze", mins(20))
    for n, count in ((30, 1), (79, 1), (80, 2), (139, 2), (140, 3)):
        pester.run(cfg, mins(n))
        assert len(pushes) == count, n
    assert levels(pushes) == ["default", "high", "max"]


def test_ack_ends_the_repeats_until_a_new_wait(pf):
    cfg, pushes = pf
    wait(cfg, T0)
    pester.run(cfg, T0)
    act(cfg, "ack", mins(5))
    act(cfg, "snooze", mins(5), ref=events.key(2, "Another"))  # the ref of no open wait: nothing
    for n in (30, 90, 150, 600):
        assert pester.run(cfg, mins(n)) == (0, 0), n
    answer(cfg)
    wait(cfg, mins(601), text="Another")
    assert pester.run(cfg, mins(601)) == (1, 0)
    assert pester.run(cfg, mins(631)) == (1, 0)
    assert [p["body"] for p in pushes] == ["#7 case 2, 0 min", "#7 case 2, 0 min", "#7 case 2, 30 min"]


def test_talk_leaves_the_repeats(pf):
    cfg, pushes = pf
    wait(cfg, T0)
    pester.run(cfg, T0)
    act(cfg, "talk", mins(5))
    pester.run(cfg, mins(30))
    assert levels(pushes) == ["default", "high"]


def test_a_snooze_file_of_waits_html_reaches_pester(pf, tmp_path, monkeypatch):
    cfg, pushes = pf
    monkeypatch.setattr(events, "_utc", lambda: stamp(mins(10)))
    ready(cfg, T0)
    pester.run(cfg, T0)
    queue = tmp_path / "queue"
    queue.mkdir()
    (queue / "a1.json").write_text(json.dumps({"id": "7", "qhash": pester_state(cfg)["waits"][
        f"7|{events.key('ready', '7')}"]["key"], "option": "S"}), encoding="utf-8")
    assert main(["pull-answers", "--queue", str(queue)], cfg=cfg, personas={"roles": {}}) == 0
    assert pester.run(cfg, mins(30)) == (0, 0)  # snoozed at 09:10 until 10:10
    assert pester.run(cfg, mins(70)) == (1, 0)


# AC 4: the pile-up


def pile_titles(pushes) -> list[tuple[str, str]]:
    return [(p["title"], p["priority"]) for p in pushes if "pile-up" in p["title"]]


def test_3_open_waits_make_a_pile_up_at_most_each_4_hours(pf):
    cfg, pushes = pf
    wait(cfg, mins(-20), "7")
    wait(cfg, mins(-10), "8", case=3, text="Approve?")
    pester.run(cfg, mins(-10))
    assert pester_state(cfg)["pileup"] is None and pile_titles(pushes) == []  # 2 waits: none
    ready(cfg, T0, "9")
    pester.run(cfg, T0)
    assert pile_titles(pushes) == [("Workbench pile-up: 3 waiting", "max")]
    assert pushes[-1]["body"] == "#7 case 2, 20 min\n#8 case 3, 10 min\n#9 In Review, 0 min"
    pile = pester_state(cfg)["pileup"]
    assert pile == {"since": T0.isoformat(), "last": T0.isoformat(),
                    "refs": [f"7|{events.key(2, 'Which option?')}", f"8|{events.key(3, 'Approve?')}",
                             f"9|{events.key('ready', '9')}"]}
    for n in range(5, 240, 5):  # +3 h and the rest: none
        pester.run(cfg, mins(n))
    assert len(pile_titles(pushes)) == 1
    pester.run(cfg, mins(240))
    assert pile_titles(pushes)[1:] == [("Workbench pile-up: 3 waiting", "max")]


def test_an_ack_ends_the_pile_up_and_a_snooze_does_not(pf):
    cfg, pushes = pf
    for item_id in ("7", "8", "9"):
        wait(cfg, T0, item_id)
    pester.run(cfg, T0)
    act(cfg, "snooze", mins(5), "8")
    pester.run(cfg, mins(5))
    assert pester_state(cfg)["pileup"] is not None and len(pile_titles(pushes)) == 1
    act(cfg, "ack", mins(10), "8")
    assert pester.run(cfg, mins(10)) == (1, 0)
    assert pushes[-1] == {"title": "Workbench pile-up cleared", "body": "2 waiting", "priority": "default",
                          "tags": "warning", "click": PAGE + "waits.html"}
    assert pester_state(cfg)["pileup"] is None
    pester.run(cfg, mins(15))
    assert len(pile_titles(pushes)) == 2


def test_1_wait_of_24_hours_out_of_the_quiet_hours(pf):
    cfg, pushes = pf
    wait(cfg, T0)
    for t in (at(9, 0, day=17), at(15, 55, day=17)):  # 24 hours, of them 7 quiet; then 23 h 55 min out of them
        pester.run(cfg, t)
    assert pile_titles(pushes) == []
    pester.run(cfg, at(16, 0, day=17))
    assert pile_titles(pushes) == [("Workbench pile-up: 1 waiting", "max")]


def test_a_pile_up_in_the_quiet_hours_waits_for_their_end(pf):
    cfg, pushes = pf
    for item_id in ("7", "8", "9"):
        wait(cfg, at(23, 30), item_id)
    pester.run(cfg, at(23, 30))
    assert titles(pushes) == ["Workbench: 3 waiting"] and pester_state(cfg)["pileup"]["last"] is None
    pester.run(cfg, at(5, 55, day=17))
    assert len(pile_titles(pushes)) == 0
    pester.run(cfg, at(6, 0, day=17))
    assert pile_titles(pushes) == [("Workbench pile-up: 3 waiting", "max")]
    for item_id in ("7", "8"):
        answer(cfg, item_id)
    pester.run(cfg, at(23, 30, day=17))  # cleared in the quiet hours: the push waits too
    assert len(pushes) == 3 and pester_state(cfg)["pileup"] is not None
    pester.run(cfg, at(6, 0, day=18))
    assert pile_titles(pushes)[-1] == ("Workbench pile-up cleared", "default")


def test_a_pile_up_that_ends_unsent_ends_with_no_push(pf):
    cfg, pushes = pf
    for item_id in ("7", "8", "9"):
        wait(cfg, at(23, 30), item_id)
    pester.run(cfg, at(23, 30))
    answer(cfg, "7")
    pester.run(cfg, at(6, 0, day=17))
    assert pile_titles(pushes) == [] and pester_state(cfg)["pileup"] is None


def spec_item(cfg, tmp_path, item_id, text, merged=False) -> None:
    spec = tmp_path / f"spec-{item_id}.md"
    spec.write_text(text, encoding="utf-8")
    st = state.new(item_id)
    st["spec"]["path"] = str(spec)
    if merged:
        st["records"]["merge"] = {"sha": "0" * 40, "time": stamp(T0), "by": "owner"}
    state.save(cfg, st)


def test_the_pile_up_names_the_items_that_build_after_a_wait(pf, tmp_path):
    cfg, pushes = pf
    spec_item(cfg, tmp_path, "20", "# T\n\n**Build after:** #7. #8 edits the same file.\n")
    spec_item(cfg, tmp_path, "21", "**Build after:** #7 and #9\n")
    spec_item(cfg, tmp_path, "22", "**Build after:** #7\n", merged=True)
    spec_item(cfg, tmp_path, "23", "**Build after:** none. #7 builds after this item.\n")
    for item_id in ("7", "8", "9"):
        wait(cfg, T0, item_id)
    pester.run(cfg, T0)
    assert pushes[-1]["body"] == ("#7 case 2, 0 min, blocks #20 #21\n#8 case 2, 0 min\n"
                                  "#9 case 2, 0 min, blocks #21")


def titles(pushes) -> list[str]:
    return [p["title"] for p in pushes]


# AC 5: the response log


def log(cfg) -> list[dict]:
    path = state.home(cfg) / pester.LOG
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


QUIET = {"quiet": "23:00-06:00", "zone": CHI}


@pytest.mark.parametrize("start,end,minutes", [
    (at(22, 30), at(7, 0, day=17), 420), (at(9), at(10), 0), (at(23, 30), at(23, 45), 15),
    (at(5, 0, day=17), at(5, 30, day=17), 30), (at(22), at(22, 0, day=18), 840), (at(9), at(9), 0)])
def test_quiet_minutes(start, end, minutes):
    assert pester.quiet_minutes(QUIET, start, end) == minutes


def test_quiet_minutes_of_a_window_inside_1_day():
    assert pester.quiet_minutes({**QUIET, "quiet": "12:00-14:00"}, at(11), at(13, day=17)) == 120 + 60


def test_quiet_minutes_across_the_end_of_summer_time():
    """1 November 2026: 02:00 CDT becomes 01:00 CST, so the quiet night of the 31st lasts 8 hours."""
    start = dt.datetime(2026, 10, 31, 22, 0, tzinfo=CHI)
    assert pester.quiet_minutes(QUIET, start, dt.datetime(2026, 11, 1, 7, 0, tzinfo=CHI)) == 8 * 60


def test_a_push_at_22_30_acked_at_07_00_took_90_minutes(pf):
    cfg, _ = pf
    wait(cfg, at(22, 30))
    pester.run(cfg, at(22, 30))
    act(cfg, "ack", at(7, 0, day=17))
    pester.run(cfg, at(7, 0, day=17))
    ref = f"7|{events.key(2, 'Which option?')}"
    assert log(cfg) == [{"id": 1, "time": at(22, 30).isoformat(), "type": "wait", "refs": [ref],
                         "priority": "default"},
                        {"push": 1, "time": at(7, 0, day=17).isoformat(), "how": "ack", "minutes": 90}]


def test_2_pushes_of_1_wait_answered_give_2_lines(pf):
    cfg, _ = pf
    wait(cfg, T0)
    pester.run(cfg, T0)
    pester.run(cfg, mins(30))
    answer(cfg)
    pester.run(cfg, mins(40))
    assert [(x.get("push"), x.get("how"), x.get("minutes")) for x in log(cfg)[2:]] == [(1, "ended", 40),
                                                                                     (2, "ended", 10)]


def test_only_the_first_response_to_a_push_is_logged(pf):
    cfg, _ = pf
    wait(cfg, T0)
    pester.run(cfg, T0)
    act(cfg, "talk", mins(3))
    act(cfg, "snooze", mins(10))
    pester.run(cfg, mins(10))
    act(cfg, "snooze", mins(20))
    pester.run(cfg, mins(20))
    assert [x.get("how") for x in log(cfg)] == [None, "talk"]


def test_a_pile_up_push_is_answered_by_any_of_its_waits(pf):
    cfg, _ = pf
    for item_id in ("7", "8", "9"):
        wait(cfg, T0, item_id)
    pester.run(cfg, T0)
    answer(cfg, "8")
    pester.run(cfg, mins(5))  # the pile-up ends too
    got = [(x.get("type"), x.get("push"), x.get("how")) for x in log(cfg)]
    assert got == [("wait", None, None), ("pileup", None, None), (None, 1, "ended"), (None, 2, "ended"),
                   ("cleared", None, None)]
    assert log(cfg)[-1]["refs"] == []


# The review of the build: a wait before its save, a send that fails after a push, a time out of range


def test_a_new_wait_goes_before_state_json_shows_it(pf):
    cfg, pushes = pf
    item(cfg, status="running")  # the stage machine appends the line before it saves the wait
    events.append(cfg, "wait", "7", case=2, text="Which option?", key=events.key(2, "Which option?"),
                  time=stamp(T0))
    assert pester.run(cfg, T0) == (1, 0)
    item(cfg)  # the save
    pester.run(cfg, mins(30))
    assert levels(pushes) == ["default", "high"]


def test_a_failed_pile_up_push_keeps_the_wait_push_before_it(pf, monkeypatch):
    cfg, pushes = pf
    for item_id in ("7", "8", "9"):
        wait(cfg, T0, item_id)
    monkeypatch.setattr(notify, "send", lambda command, push: "the command exited 3" if "pile-up" in push["title"]
                        else pushes.append(push))
    with pytest.raises(notify.Failed):
        pester.run(cfg, T0)
    assert [p["title"] for p in pushes] == ["Workbench: 3 waiting"] and [x["id"] for x in log(cfg)] == [1]
    monkeypatch.setattr(notify, "send", lambda command, push: pushes.append(push))
    assert pester.run(cfg, mins(5)) == (1, 0)
    assert [p["title"] for p in pushes] == ["Workbench: 3 waiting", "Workbench pile-up: 3 waiting"]


@pytest.mark.parametrize("time", ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00", "2026-01-01T00:00:00Z",
                                  None])
def test_a_line_time_out_of_range_is_the_run_time(pf, time):
    cfg, pushes = pf
    item(cfg)
    events.append(cfg, "wait", "7", case=2, text="Which option?", key=events.key(2, "Which option?"), time=time)
    assert pester.run(cfg, T0) == (1, 0)
    assert pester_state(cfg)["waits"][f"7|{events.key(2, 'Which option?')}"]["start"] == T0.isoformat()
    assert pester.run(cfg, mins(30)) == (1, 0)


# Rework round 1: a pile-up that forms again, a run while off, a failed write of the response log


def test_a_pile_up_that_forms_again_within_4_hours_waits_for_them(pf):
    cfg, pushes = pf
    for item_id in ("7", "8", "9"):
        wait(cfg, T0, item_id)
    pester.run(cfg, T0)
    answer(cfg, "9")
    pester.run(cfg, mins(5))
    assert pile_titles(pushes) == [("Workbench pile-up: 3 waiting", "max"), ("Workbench pile-up cleared", "default")]
    wait(cfg, mins(10), "10")
    for n in range(10, 240, 5):  # formed again at 09:10: no pile-up push before 13:00
        pester.run(cfg, mins(n))
    assert len(pile_titles(pushes)) == 2 and pester_state(cfg)["pileup"]["since"] == mins(10).isoformat()
    pester.run(cfg, mins(240))
    assert pile_titles(pushes)[2:] == [("Workbench pile-up: 3 waiting", "max")]


def test_a_run_while_off_reads_the_lines_and_the_first_run_on_pushes_only_open_waits(pf, capsys, monkeypatch):
    cfg, pushes = pf
    cfg["pester"]["enabled"] = False
    for item_id, n in (("7", 0), ("8", 1), ("9", 2)):
        wait(cfg, mins(n), item_id)
    monkeypatch.setattr(pester, "clock", lambda: mins(5))
    assert wb_pester(cfg, capsys) == (0, ["WB: PESTER OFF"])
    assert pester_state(cfg)["offset"] == (state.home(cfg) / events.FILE).stat().st_size
    answer(cfg, "8")  # ended while off
    cfg["pester"]["enabled"] = True
    assert pester.run(cfg, mins(10)) == (1, 0)
    assert [p["body"] for p in pushes] == ["#7 case 2, 10 min\n#9 case 2, 8 min"]


def test_a_failed_write_of_the_log_keeps_its_lines_for_the_next_run(pf):
    cfg, pushes = pf
    wait(cfg, T0)
    (state.home(cfg) / pester.LOG).mkdir()  # the append fails
    with pytest.raises(notify.Failed):
        pester.run(cfg, T0)
    answer(cfg)
    with pytest.raises(notify.Failed):
        pester.run(cfg, mins(5))
    (state.home(cfg) / pester.LOG).rmdir()
    assert pester.run(cfg, mins(10)) == (0, 0)
    ref = f"7|{events.key(2, 'Which option?')}"
    assert log(cfg) == [{"id": 1, "time": T0.isoformat(), "type": "wait", "refs": [ref], "priority": "default"},
                        {"push": 1, "time": mins(5).isoformat(), "how": "ended", "minutes": 5}]
    assert len(pushes) == 1  # the push was saved: never sent again


# Rework round 2: old wait lines read late, an Ack before the first push


def test_the_first_run_on_after_no_run_while_off_pushes_only_the_open_unacked_wait(pf):
    cfg, pushes = pf
    cfg["pester"]["enabled"] = False  # and no cron run while off
    for item_id, n in (("7", 0), ("8", 1), ("9", 2)):
        wait(cfg, mins(n), item_id)
    answer(cfg, "8")  # ended while off
    act(cfg, "ack", mins(3), "9")  # acked while off
    cfg["pester"]["enabled"] = True
    assert pester.run(cfg, mins(30)) == (1, 0)
    assert [p["body"] for p in pushes] == ["#7 case 2, 30 min"]
    assert pester.run(cfg, mins(60)) == (1, 0)  # the repeat of #7 only
    assert [p["body"] for p in pushes][1:] == ["#7 case 2, 1 h 0 min"]


@pytest.mark.parametrize("late,count", [(10, 1), (11, 0)])
def test_only_a_wait_line_of_the_last_10_minutes_goes_before_state_json_shows_it(pf, late, count):
    cfg, pushes = pf
    item(cfg, status="running")  # the line, and no save of the wait
    events.append(cfg, "wait", "7", case=2, text="Which option?", key=events.key(2, "Which option?"),
                  time=stamp(T0))
    assert pester.run(cfg, mins(late)) == (count, 0)
    assert len(pester_state(cfg)["waits"]) == count


def test_a_batch_with_a_wait_and_its_ack_pushes_nothing(pf):
    cfg, pushes = pf
    wait(cfg, T0)
    act(cfg, "ack", mins(1))
    for n in (2, 32, 92):
        assert pester.run(cfg, mins(n)) == (0, 0), n
    assert pushes == [] and log(cfg) == []


def test_the_10_minutes_are_of_the_time_of_the_wait_line(pf):
    cfg, pushes = pf
    wait(cfg, mins(12), "8")
    assert pester.run(cfg, mins(12)) == (1, 0)
    item(cfg, status="running")  # a line of 09:00 appended late, and no save of the wait
    events.append(cfg, "wait", "7", case=2, text="Which option?", key=events.key(2, "Which option?"),
                  time=stamp(T0))
    assert pester.run(cfg, mins(15)) == (0, 0)
    assert [p["body"] for p in pushes] == ["#8 case 2, 0 min"]


# Rework round 3: the 10 minutes are of the time of the line itself, never of a clamped time


@pytest.mark.parametrize("time", [stamp(T0 - dt.timedelta(days=31)), stamp(T0 + dt.timedelta(minutes=5)), None])
@pytest.mark.parametrize("status,count", [("running", 0), ("waiting", 1)])
def test_a_wait_line_out_of_range_needs_still_open_before_its_first_push(pf, monkeypatch, time, status, count):
    cfg, pushes = pf
    item(cfg, status=status)  # running: the wait ended; waiting: state.json shows it
    events.append(cfg, "wait", "7", case=2, text="Which option?", key=events.key(2, "Which option?"), time=time)
    checked, still_open = [], notify.still_open
    monkeypatch.setattr(notify, "still_open", lambda c, w: checked.append(w["item"]) or still_open(c, w))
    assert pester.run(cfg, T0) == (count, 0)
    assert checked == ["7"] and len(pester_state(cfg)["waits"]) == count
    wait(cfg, mins(1), "8")  # a fresh wait goes as before
    item(cfg, "8", status="running")
    assert pester.run(cfg, mins(5)) == (1, 0)
    assert pushes[-1]["body"] == "#8 case 2, 4 min"


# 3 races before pester goes live


@pytest.mark.parametrize("late,count", [(1, 1), (60, 1), (61, 0)])
def test_a_wait_line_up_to_1_minute_after_the_clock_gets_its_first_push(pf, late, count):
    cfg, pushes = pf
    item(cfg, status="running")  # the line, and no save of the wait
    events.append(cfg, "wait", "7", case=2, text="Which option?", key=events.key(2, "Which option?"),
                  time=stamp(T0 + dt.timedelta(seconds=late)))
    assert pester.run(cfg, T0) == (count, 0)
    assert len(pester_state(cfg)["waits"]) == count
    if count:
        assert pushes[0]["body"] == "#7 case 2, 0 min"
        item(cfg)  # the stage machine's save
        assert pester.run(cfg, mins(30)) == (1, 0)
        assert levels(pushes) == ["default", "high"]


def test_a_failed_state_write_after_the_append_adds_no_duplicate(pf, monkeypatch):
    cfg, pushes = pf
    wait(cfg, T0)
    log_path, write_json, failed = state.home(cfg) / pester.LOG, state.write_json, []

    def write(path, data):
        if path.name == pester.STATE and log_path.exists() and not failed:
            failed.append(1)  # the append is done, the state write after it fails
            raise OSError("disk")
        write_json(path, data)

    monkeypatch.setattr(state, "write_json", write)
    with pytest.raises(notify.Failed):
        pester.run(cfg, T0)
    answer(cfg)
    for n in (5, 10):
        pester.run(cfg, mins(n))
    ref = f"7|{events.key(2, 'Which option?')}"
    assert log(cfg) == [{"id": 1, "time": T0.isoformat(), "type": "wait", "refs": [ref], "priority": "default"},
                        {"push": 1, "time": mins(5).isoformat(), "how": "ended", "minutes": 5}]
    assert len(pushes) == 1


def test_pending_lines_that_the_log_does_not_hold_are_appended(pf):
    cfg, pushes = pf
    wait(cfg, T0)
    pester.run(cfg, T0)
    size = (state.home(cfg) / pester.LOG).stat().st_size
    line = {"push": 1, "time": mins(1).isoformat(), "how": "talk", "minutes": 1.0}
    path = state.home(cfg) / pester.STATE
    path.write_text(json.dumps({**pester_state(cfg), "pending": [line], "pending_at": size}), encoding="utf-8")
    pester.run(cfg, mins(2))  # a failed append: the log reads fine, and lacks the line
    assert log(cfg)[-1] == line and len(log(cfg)) == 2


def test_a_new_wait_line_after_an_ack_gets_a_new_default_push(pf):
    cfg, pushes = pf
    wait(cfg, T0)
    pester.run(cfg, T0)
    act(cfg, "ack", mins(5))
    events.append(cfg, "wait", "7", case=2, text="Which option?", key=events.key(2, "Which option?"),
                  time=stamp(mins(10)))  # the same case and text again
    assert pester.run(cfg, mins(10)) == (1, 0)
    assert levels(pushes) == ["default", "default"]
