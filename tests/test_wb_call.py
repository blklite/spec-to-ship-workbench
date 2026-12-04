"""`wb call`, the activation rule, the tick and the call to the owner when the pushes are often
ignored."""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import http.client
import io
import json
import os
import types
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import pytest

from runner import UsageError
from wb import call, events, notify, pester, pull, state
from wb.cli import main
from wb_fakes import make_cfg

CHI = ZoneInfo("America/North_Dakota/Center")


def at(hour: int, minute: int = 0, day: int = 16) -> dt.datetime:
    """A day in November in Central time, in UTC as the command line passes it."""
    return dt.datetime(2026, 11, day, hour, minute, tzinfo=CHI).astimezone(dt.timezone.utc)


NOW = at(10)


@pytest.fixture
def cf(tmp_path, monkeypatch):
    """(cfg, the pushes of a fake send, a writer of the env file)."""
    cfg, _ = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
    cfg["notify"] = {**cfg["notify"], "command": ["unused"]}
    cfg["pester"] = {**cfg["pester"], "enabled": True}
    cfg["call"] = {"env_file": str(tmp_path / "wb-call.env")}
    state.home(cfg).mkdir()
    pushes = []
    monkeypatch.setattr(notify, "send", lambda command, push: pushes.append(push))

    def write_env(**values) -> None:
        path = tmp_path / "wb-call.env"
        path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
        os.chmod(path, 0o600)
    return cfg, pushes, write_env


def write_log(cfg, lines, history=True) -> None:
    """The lines as pester-log.jsonl; with history, first a cleared push of 15 days before NOW, so pester has logged
    14 days (the gate of the rule; cleared is never counted)."""
    first = [push_at(0, NOW - dt.timedelta(days=15), "cleared")] if history else []
    with open(state.home(cfg) / pester.LOG, "w", encoding="utf-8") as f:
        f.write("".join(json.dumps(x) + "\n" for x in first + lines))


def answered(minutes: list[float], now=NOW, start=1) -> list[dict]:
    """1 wait push for each value, an hour apart before now, each with its first response after those minutes."""
    out = []
    for n, m in enumerate(minutes, start):
        t = now - dt.timedelta(hours=n)
        out += [{"id": n, "time": t.isoformat(), "type": "wait", "refs": ["7|r"], "priority": "default"},
                {"push": n, "time": (t + dt.timedelta(minutes=m)).isoformat(), "how": "snooze", "minutes": m}]
    return out


def push_at(n: int, t: dt.datetime, kind="wait") -> dict:
    return {"id": n, "time": t.isoformat(), "type": kind, "refs": ["7|r"], "priority": "default"}


def call_state(cfg) -> dict:
    return json.loads((state.home(cfg) / call.STATE).read_text(encoding="utf-8"))


# AC 1: the activation rule


@pytest.mark.parametrize("late,mode", [(49, "off"), (50, "off"), (51, "on")])
def test_check_49_50_51_late_of_100(cf, late, mode):
    cfg, pushes, _ = cf
    write_log(cfg, answered([121] * late + [120] * (100 - late)))  # 120 is not late
    assert call.check(cfg, NOW) == mode
    assert call_state(cfg)["mode"] == mode
    assert len(pushes) == (mode == "on")  # a first off is no change


def test_check_9_of_9_late_is_off(cf):
    cfg, pushes, _ = cf
    write_log(cfg, answered([500] * 9))
    assert call.check(cfg, NOW) == "off" and pushes == []
    write_log(cfg, answered([500] * 10))
    assert call.check(cfg, NOW) == "on" and len(pushes) == 1


@pytest.mark.parametrize("now,mode", [(at(7), "off"), (at(8, 31), "on")])
def test_check_push_2230_unanswered_at_0700_not_late(cf, now, mode):
    """22:30 to 07:00 is 90 minutes out of the quiet hours: not yet counted; at 08:31 it is 181, late."""
    cfg, _, _ = cf
    write_log(cfg, answered([121] * 5 + [100] * 5, now=at(22, 30, day=15), start=1) + [push_at(99, at(22, 30, 15))])
    assert call.check(cfg, now) == mode


def test_check_an_unanswered_push_at_120_minutes_counts_as_not_late(cf):
    cfg, _, _ = cf
    lines = answered([121] * 5 + [100] * 4)
    write_log(cfg, lines + [push_at(99, NOW - dt.timedelta(minutes=120))])
    assert call.check(cfg, NOW) == "off"  # 5 of 10: counted, not late
    write_log(cfg, lines + [push_at(99, NOW - dt.timedelta(minutes=121))])
    assert call.check(cfg, NOW) == "on"
    write_log(cfg, answered([121] * 6 + [100] * 3) + [push_at(99, NOW - dt.timedelta(minutes=120))])
    assert call.check(cfg, NOW) == "on"  # 6 of 10: at 120 minutes the push counts


@pytest.mark.parametrize("age,mode", [(dt.timedelta(days=14, minutes=-1), "on"), (dt.timedelta(days=14), "off"),
                                      (dt.timedelta(days=14, hours=12), "off"), (dt.timedelta(days=15), "off")])
def test_check_leaves_out_15_day_old_push(cf, age, mode):
    cfg, _, _ = cf
    old = NOW - age
    write_log(cfg, answered([121] * 5 + [100] * 5) + [
        push_at(99, old), {"push": 99, "time": (old + dt.timedelta(hours=3)).isoformat(), "how": "ack",
                           "minutes": 180}])
    assert call.check(cfg, NOW) == mode


def test_check_leaves_out_cleared_pushes_and_counts_pileups(cf):
    cfg, _, _ = cf
    base = answered([121] * 5 + [100] * 5)
    write_log(cfg, base + [push_at(99, NOW - dt.timedelta(hours=5), "cleared")])
    assert call.check(cfg, NOW) == "off"
    write_log(cfg, base + [push_at(99, NOW - dt.timedelta(hours=5), "pileup")])
    assert call.check(cfg, NOW) == "on"


@pytest.mark.parametrize("logged,mode", [(dt.timedelta(hours=3), "off"), (dt.timedelta(days=14, minutes=-1), "off"),
                                         (dt.timedelta(days=14), "on")])
def test_check_stays_off_until_pester_has_logged_14_days(cf, logged, mode):
    """Delivery: the calls stay off until pester has logged 14 days, even with 10 late pushes on its first day."""
    cfg, pushes, _ = cf
    late = []  # 10 late pushes, 10 minutes apart, the oldest 2 h 50 min ago: inside each logged span
    for n in range(1, 11):
        t = NOW - dt.timedelta(minutes=70 + 10 * n)
        late += [push_at(n, t), {"push": n, "time": NOW.isoformat(), "how": "ack", "minutes": 500}]
    write_log(cfg, [push_at(0, NOW - logged, "cleared")] + late, history=False)
    assert call.check(cfg, NOW) == mode
    assert len(pushes) == (mode == "on")


def test_check_forced_on_needs_no_14_days(cf):
    cfg, _, write_env = cf
    write_log(cfg, answered([500] * 10), history=False)
    write_env(WB_CALL_MODE="on")
    assert call.check(cfg, NOW) == "on"


def test_check_with_no_log_is_off(cf):
    cfg, pushes, _ = cf
    assert call.check(cfg, NOW) == "off" and pushes == []
    assert call_state(cfg)["mode"] == "off"


def test_check_on_to_on_no_push(cf):
    cfg, pushes, _ = cf
    write_log(cfg, answered([500] * 10))
    assert call.check(cfg, NOW) == "on"
    assert pushes[0]["title"] == "Workbench calls on"
    assert call.check(cfg, NOW + dt.timedelta(days=1)) == "on"
    assert len(pushes) == 1
    write_log(cfg, answered([5] * 10, now=NOW + dt.timedelta(days=2)))
    assert call.check(cfg, NOW + dt.timedelta(days=2)) == "off"
    assert [p["title"] for p in pushes] == ["Workbench calls on", "Workbench calls off"]


def test_check_forced_off_stays_off(cf):
    cfg, pushes, write_env = cf
    write_log(cfg, answered([500] * 10))
    write_env(WB_CALL_MODE="off")
    for n in range(2):
        assert call.check(cfg, NOW + dt.timedelta(days=n)) == "off"
    assert pushes == [] and call_state(cfg)["mode"] == "off"
    write_env(WB_CALL_MODE="auto")
    assert call.check(cfg, NOW) == "on"


def test_check_forced_on_is_stored_and_pushes_once(cf):
    cfg, pushes, write_env = cf
    write_env(WB_CALL_MODE="on")
    assert call.check(cfg, NOW) == "on" and call.check(cfg, NOW) == "on"
    assert len(pushes) == 1 and call_state(cfg)["mode"] == "on"


def test_check_a_failed_push_saves_nothing(cf, monkeypatch):
    cfg, _, _ = cf
    write_log(cfg, answered([500] * 10))
    monkeypatch.setattr(notify, "send", lambda command, push: "the command exited 1")
    with pytest.raises(notify.Failed):
        call.check(cfg, NOW)
    assert not (state.home(cfg) / call.STATE).exists()


def test_a_bad_mode_is_a_usage_error_that_never_quotes_it(cf):
    cfg, _, write_env = cf
    write_env(WB_CALL_MODE="maybe-secret")
    with pytest.raises(UsageError) as e:
        call.check(cfg, NOW)
    assert "maybe-secret" not in str(e.value)


@pytest.mark.skipif(os.name != "posix", reason="mode bits")
def test_an_env_file_that_others_can_read_is_refused(cf, tmp_path):
    cfg, _, write_env = cf
    write_env(WB_CALL_MODE="off")
    os.chmod(tmp_path / "wb-call.env", 0o640)
    with pytest.raises(UsageError, match="mode 600"):
        call.check(cfg, NOW)


def test_a_line_that_is_not_key_value_never_quotes_it(cf, tmp_path):
    cfg, _, write_env = cf
    write_env()
    (tmp_path / "wb-call.env").write_text("# a comment\n\nTOKENVALUE\n", encoding="utf-8")
    with pytest.raises(UsageError) as e:
        call.check(cfg, NOW)
    assert "line 3" in str(e.value) and "TOKENVALUE" not in str(e.value)


def test_the_command_line_prints_the_mode(cf, monkeypatch, capsys):
    cfg, _, _ = cf
    monkeypatch.setattr(call, "clock", lambda: NOW)
    assert main(["call", "check"], cfg=cfg, personas={"roles": {}}) == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == "WB: CALL off"


# AC 2: when it calls

SID = "AC" + "f" * 32  # built at run time: no file holds a SID
KEY_SID, SECRET = "SK" + "e" * 32, "s3" + "cret" * 8
TO, FROM = "+1555" + "0100", "+1555" + "0199"
BASE = "https://voice.example.invalid"
WORK_ITEM = "https://dev.example.invalid/org/proj/_workitems/edit/"
TITLE = "Turn the blue widget sideways"
CASE_TEXT = "Which colour should the widget have?"


class Opener:
    """A fake urlopen: records each request; status, or an exception to raise."""

    def __init__(self, result=201, reply=b"{}"):
        self.calls, self.result, self.reply = [], result, reply

    def __call__(self, req, timeout):
        form = dict(urllib.parse.parse_qsl(req.data.decode("ascii")))
        self.calls.append({"url": req.full_url, "auth": req.get_header("Authorization"), "form": form,
                           "method": req.get_method(), "timeout": timeout})
        if isinstance(self.result, Exception):
            raise self.result
        return contextlib.nullcontext(types.SimpleNamespace(status=self.result, read=self.read))

    def read(self, limit=-1):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


REAL_STILL_OPEN = notify.still_open


@pytest.fixture
def tk(cf, tmp_path, monkeypatch):
    """(cfg, pushes, write_env, the fake opener, a writer of the waits): calls on since 2 days, the env file full.
    notify.still_open says each wait is open, whatever its ref; test_tick_skips_a_wait_that_closed uses the real
    one."""
    cfg, pushes, write_env = cf
    monkeypatch.setattr(notify, "still_open", lambda cfg, entry: True)
    write_env(TWILIO_ACCOUNT_SID=SID, TWILIO_API_KEY_SID=KEY_SID, TWILIO_API_KEY_SECRET=SECRET, WB_CALL_FROM=FROM,
              WB_CALL_TO=TO, WB_CALL_MODE="auto", WB_VOICE_PUBLIC_BASE=BASE)
    state.write_json(state.home(cfg) / call.STATE, {"mode": "on", "since": (NOW - dt.timedelta(days=2)).isoformat(),
                                                    "last_call": None})

    def waits(*entries) -> None:
        out = {}
        for e in entries:
            w = {"item": "7", "kind": "wait", "key": "a" * 16, "case": 2, "start": (NOW - dt.timedelta(hours=2))
                 .isoformat(), "pushes": 3, "last": None, "snooze": None, "acked": False, **e}
            out[f"{w['item']}|{w['key']}"] = w
            if not state.exists(cfg, w["item"]):
                spec = tmp_path / f"spec-{w['item']}.md"
                number = w["ado"] if "ado" in w else 4200 + int(w["item"])
                spec.write_text(f"# {TITLE}\n\n**Work item:** {WORK_ITEM}{number}\n", encoding="utf-8")
                st = state.new(w["item"])
                st.update(status="waiting", question={"case": 2, "text": CASE_TEXT, "run_folder": None},
                          spec={"path": str(spec), "sha256": None})
                state.save(cfg, st)
        state.write_json(state.home(cfg) / pester.STATE, {"waits": out, "pileup": None})
    return cfg, pushes, write_env, Opener(), waits


def test_tick_pushes3_calls(tk):
    cfg, pushes, _, opener, waits = tk
    waits({})
    assert call.tick(cfg, NOW, opener) == 1
    [c] = opener.calls
    assert c["url"] == f"https://api.twilio.com/2010-04-01/Accounts/{SID}/Calls.json" and c["method"] == "POST"
    assert c["auth"] == "Basic " + base64.b64encode(f"{KEY_SID}:{SECRET}".encode()).decode()
    assert (c["form"]["To"], c["form"]["From"], c["form"]["Timeout"]) == (TO, FROM, "30")
    assert "1 wait, the oldest 2 h 0 min. Items 4207." in c["form"]["Twiml"]
    assert call_state(cfg)["last_call"] == NOW.isoformat() and pushes == []


def test_tick_pushes2_none(tk):
    cfg, _, _, opener, waits = tk
    waits({"pushes": 2})
    assert call.tick(cfg, NOW, opener) == 0 and opener.calls == []


def test_tick_snoozed_none(tk):
    cfg, _, _, opener, waits = tk
    waits({"snooze": (NOW + dt.timedelta(minutes=1)).isoformat()})
    assert call.tick(cfg, NOW, opener) == 0 and opener.calls == []
    waits({"snooze": NOW.isoformat()})  # the snooze ended
    assert call.tick(cfg, NOW, opener) == 1


def test_tick_acked_none(tk):
    cfg, _, _, opener, waits = tk
    waits({"acked": True, "pushes": 9})
    assert call.tick(cfg, NOW, opener) == 0 and opener.calls == []


@pytest.mark.parametrize("hour,minute,calls", [(23, 30, 0), (22, 59, 1), (5, 59, 0), (6, 0, 1)])
def test_tick_2330_none(tk, hour, minute, calls):
    cfg, _, _, opener, waits = tk
    waits({})
    assert call.tick(cfg, at(hour, minute), opener) == calls and len(opener.calls) == calls


def test_tick_two_ticks_30_min_one_call(tk):
    cfg, _, _, opener, waits = tk
    waits({})
    assert [call.tick(cfg, NOW + dt.timedelta(minutes=m), opener) for m in (0, 30, 59, 60)] == [1, 0, 0, 1]


def test_tick_pileup_calls(tk):
    cfg, _, _, opener, waits = tk
    waits({"pushes": 1}, {"item": "8", "key": "b" * 16, "pushes": 1, "acked": True})
    pile = {"type": "pileup", "refs": ["7|" + "a" * 16, "8|" + "b" * 16], "priority": "max"}
    write_log(cfg, [{**pile, "id": 1, "time": (NOW - dt.timedelta(days=3)).isoformat()}])  # before the calls went on
    assert call.tick(cfg, NOW, opener) == 0
    write_log(cfg, [{**pile, "id": 2, "time": (NOW - dt.timedelta(minutes=1)).isoformat()}])
    assert call.tick(cfg, NOW, opener) == 1
    assert "1 wait," in opener.calls[0]["form"]["Twiml"]  # the acked wait is not named
    assert call.tick(cfg, NOW + dt.timedelta(minutes=61), opener) == 0  # the pile-up was before the last call


@pytest.mark.parametrize("pile", [False, True])
def test_tick_skips_a_wait_that_closed(tk, monkeypatch, pile):
    """A cached wait of pester-state.json whose item was answered since the last pester run gives no call."""
    cfg, _, _, opener, waits = tk
    monkeypatch.setattr(notify, "still_open", REAL_STILL_OPEN)
    key = events.key(2, CASE_TEXT)  # the ref of the open wait of the item
    waits({"key": key, "pushes": 1 if pile else 3})
    if pile:
        write_log(cfg, [{"type": "pileup", "refs": [f"7|{key}"], "priority": "max", "id": 1,
                         "time": (NOW - dt.timedelta(minutes=1)).isoformat()}], history=False)
    st = state.load(cfg, "7")
    st.update(status="running", question=None)  # answered
    state.save(cfg, st)
    assert call.tick(cfg, NOW, opener) == 0 and opener.calls == []
    st.update(status="waiting", question={"case": 2, "text": CASE_TEXT, "run_folder": None})
    state.save(cfg, st)
    assert call.tick(cfg, NOW, opener) == 1


def test_tick_off_none(tk):
    cfg, _, write_env, opener, waits = tk
    waits({})
    state.write_json(state.home(cfg) / call.STATE, {"mode": "off", "since": None, "last_call": None})
    assert call.tick(cfg, NOW, opener) == 0
    env = call.env(cfg)
    write_env(**{**env, "WB_CALL_MODE": "on"})  # forced on: no wait for the next check
    assert call.tick(cfg, NOW, opener) == 1
    write_env(**{**env, "WB_CALL_MODE": "off"})
    state.write_json(state.home(cfg) / call.STATE, {"mode": "on", "since": None, "last_call": None})
    assert call.tick(cfg, NOW, opener) == 0
    write_env(**env)
    cfg["pester"]["enabled"] = False
    assert call.tick(cfg, NOW, opener) == 0 and len(opener.calls) == 1


def test_tick_with_no_pester_state_none(tk):
    cfg, _, _, opener, _ = tk
    assert call.tick(cfg, NOW, opener) == 0 and opener.calls == []


@pytest.mark.parametrize("error", [urllib.error.HTTPError("u", 500, "Server Error", {}, None),
                                   urllib.error.URLError("no route"), TimeoutError(),
                                   http.client.BadStatusLine("garbled")])
def test_tick_twilio_500_pushes_and_blocks_60_min(tk, error):
    cfg, pushes, _, opener, waits = tk
    waits({})
    opener.result = error
    with pytest.raises(notify.Failed) as e:
        call.tick(cfg, NOW, opener)
    assert len(pushes) == 1 and len(opener.calls) == 1
    text = json.dumps(pushes) + str(e.value)
    assert ("HTTP 500" if isinstance(error, urllib.error.HTTPError) else type(error).__name__) in pushes[0]["body"]
    for private in (SID, KEY_SID, SECRET, TO, FROM, "api.twilio.com"):
        assert private not in text
    opener.result = 201
    assert call.tick(cfg, NOW + dt.timedelta(minutes=59), opener) == 0 and len(opener.calls) == 1
    assert call.tick(cfg, NOW + dt.timedelta(minutes=60), opener) == 1 and len(pushes) == 1


def test_tick_no_title_in_twiml(tk):
    cfg, _, _, opener, waits = tk
    waits({}, {"item": "9", "key": "c" * 16, "start": (NOW - dt.timedelta(hours=5)).isoformat(), "ado": 746})
    call.tick(cfg, NOW, opener)
    body = opener.calls[0]["form"]["Twiml"]
    assert "2 waits, the oldest 5 h 0 min. Items 746, 4207." in body
    for words in (TITLE, CASE_TEXT, "Turn", "colour"):
        assert words not in body


def test_tick_names_the_item_id_with_no_work_item_link(tk):
    cfg, _, _, opener, waits = tk
    waits({"item": "alpha-1", "ado": "none"})
    call.tick(cfg, NOW, opener)
    assert "Items alpha-1." in opener.calls[0]["form"]["Twiml"]


def test_tick_a_missing_key_is_a_usage_error(tk):
    cfg, _, write_env, opener, waits = tk
    waits({})
    env = call.env(cfg)
    del env["WB_CALL_TO"]
    write_env(**env)
    with pytest.raises(UsageError, match="WB_CALL_TO"):
        call.tick(cfg, NOW, opener)
    assert opener.calls == []


def test_the_command_line_prints_the_calls(tk, monkeypatch, capsys):
    cfg, _, _, opener, waits = tk
    waits({})
    monkeypatch.setattr(call, "clock", lambda: NOW)
    monkeypatch.setattr(call.urllib.request, "urlopen", opener)
    assert main(["call", "tick"], cfg=cfg, personas={"roles": {}}) == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == "WB: CALL calls=1"
    assert main(["call", "tick"], cfg=cfg, personas={"roles": {}}) == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == "WB: CALL calls=0"


# AC 3: the contract URL

GATHER = BASE + "/wb-voice/twilio/gather"


def gather(opener, n=0) -> ET.Element:
    root = ET.fromstring(opener.calls[n]["form"]["Twiml"])  # a raw & fails here
    assert root.tag == "Response" and [e.tag for e in root] == ["Pause", "Gather"]
    assert root[0].attrib == {"length": "1"} and list(root[0]) == [] and root[0].text is None
    return root[1]


def pairs(action: str) -> list[tuple[str, str]]:
    url = urllib.parse.urlsplit(action)
    assert f"{url.scheme}://{url.netloc}{url.path}" == GATHER
    return [tuple(p.rsplit(".", 1)) for p in urllib.parse.parse_qs(url.query)["w"][0].split(",")]


def ref(n: int) -> str:
    return f"{n:016x}"


@pytest.mark.parametrize("base", [BASE, BASE + "/"])
def test_gather_action_is_contract_url(tk, write_base, base):
    cfg, _, _, opener, waits = tk
    write_base(base)
    waits({"key": ref(1)}, {"item": "8", "key": ref(2), "start": (NOW - dt.timedelta(hours=3)).isoformat()})
    call.tick(cfg, NOW, opener)
    g = gather(opener)
    assert (g.get("numDigits"), g.get("timeout")) == ("1", "10")
    assert g.get("action") == f"{GATHER}?w=8.{ref(2)},7.{ref(1)}"  # oldest first
    assert [e.tag for e in g] == ["Say"] and g[0].text.endswith(call.MENU)


def test_at_most_10_pairs(tk):
    cfg, _, _, opener, waits = tk
    waits(*({"item": str(n), "key": ref(n), "start": (NOW - dt.timedelta(hours=n)).isoformat()}
            for n in range(1, 13)))
    call.tick(cfg, NOW, opener)
    g = gather(opener)
    assert pairs(g.get("action")) == [(str(n), ref(n)) for n in range(12, 2, -1)]
    assert g[0].text.startswith("12 waits, the oldest 12 h 0 min.")


def test_each_pair_snoozes_via_pull_answers(tk, tmp_path):
    cfg, _, _, opener, waits = tk
    key = events.key(2, CASE_TEXT)  # the ref of the open wait of each item, as pester holds it
    waits(*({"item": i, "key": key} for i in ("7", "8", "9")))
    call.tick(cfg, NOW, opener)
    queue = tmp_path / "queue"
    queue.mkdir()
    got = pairs(gather(opener).get("action"))
    assert sorted(i for i, _ in got) == ["7", "8", "9"]
    for n, (item_id, r) in enumerate(got):
        (queue / f"{n}.json").write_text(json.dumps({"id": item_id, "qhash": r, "option": "S"}), encoding="utf-8")
    assert pull.pull(cfg, str(queue)) == (3, 0)
    lines = [json.loads(x) for x in (state.home(cfg) / events.FILE).read_text(encoding="utf-8").splitlines()]
    assert sorted((x["kind"], x["item"], x["ref"]) for x in lines) == [("snooze", i, key) for i in ("7", "8", "9")]


@pytest.mark.parametrize("flag,menu,talk", [(None, None, False), ("0", None, False), ("1", None, True),
                                            ("1", "Custom menu.", True), (None, "Custom menu.", False)])
def test_talk_only_with_flag(tk, flag, menu, talk):
    cfg, _, write_env, opener, waits = tk
    env = call.env(cfg)
    write_env(**env, **({"WB_CALL_TALK": flag} if flag else {}), **({"WB_CALL_SAY_MENU": menu} if menu else {}))
    waits({"key": ref(1)})
    call.tick(cfg, NOW, opener)
    g = gather(opener)
    assert g.get("action") == f"{GATHER}?w=7.{ref(1)}" + ("&talk=1" if talk else "")
    say = g[0].text
    assert (call.TALK in say) is talk
    if menu:
        assert menu in say and call.MENU not in say
    else:
        assert say.endswith("Press 1 to snooze for 1 hour, 2 to acknowledge, 3 to talk it through, 9 to hang up."
                            if talk else call.MENU)


@pytest.mark.parametrize("base", ["http://voice.example.invalid", BASE + "/?x=1", BASE + "#f",
                                  "voice.example.invalid", ""])
def test_a_bad_public_base_is_a_usage_error_with_no_call(tk, write_base, base):
    cfg, _, _, opener, waits = tk
    write_base(base)
    waits({})
    with pytest.raises(UsageError, match="WB_VOICE_PUBLIC_BASE") as e:
        call.tick(cfg, NOW, opener)
    assert opener.calls == [] and call_state(cfg)["last_call"] is None
    assert not base or base not in str(e.value)


@pytest.mark.parametrize("voice,talk", [("Google.en-US-Chirp3-HD-Aoede", "0"), ("a" * 64, "1")])
def test_a_voice_sets_voice_and_language_on_the_say(tk, voice, talk):
    cfg, _, write_env, opener, waits = tk
    write_env(**call.env(cfg), WB_CALL_VOICE=voice, WB_CALL_TALK=talk)
    waits({})
    assert call.tick(cfg, NOW, opener) == 1
    say = gather(opener)[0]
    assert say.tag == "Say"
    assert say.attrib == {"voice": voice, "language": "en-US"}


def test_no_voice_or_an_empty_voice_keeps_the_twiml(tk):
    cfg, _, write_env, _, _ = tk
    values = call.env(cfg)
    order = [{"item": "7", "key": ref(1), "start": (NOW - dt.timedelta(hours=1)).isoformat()}]
    missing = call.twiml(cfg, values, order, NOW)
    write_env(**values, WB_CALL_VOICE="")
    empty = call.twiml(cfg, call.env(cfg), order, NOW)
    assert missing == empty
    assert "<Say>" in missing
    assert ET.fromstring(missing).find("./Gather/Say").attrib == {}


@pytest.mark.parametrize("voice", ["Google en-US", 'a"b', "<x>", "a" * 65, "é", "a_b"])
def test_a_bad_voice_is_a_usage_error_with_no_call(tk, voice):
    cfg, _, write_env, opener, waits = tk
    write_env(**call.env(cfg), WB_CALL_VOICE=voice)
    waits({})
    with pytest.raises(UsageError) as error:
        call.tick(cfg, NOW, opener)
    assert str(error.value) == "WB_CALL_VOICE must be 1 to 64 letters, digits, dots or dashes"
    assert opener.calls == [] and call_state(cfg)["last_call"] is None


@pytest.fixture
def write_base(tk):
    cfg, _, write_env, _, _ = tk
    return lambda base: write_env(**{**call.env(cfg), "WB_VOICE_PUBLIC_BASE": base})


@pytest.mark.parametrize("line", ["**Work item:** #4242.", "**Work item:** <https://dev.example.invalid/edit/4242>.",
                                  "**Work item:** [link](https://dev.example.invalid/edit/4242),"])
def test_tick_takes_the_ado_number_from_the_spec_header_forms(tk, tmp_path, line):
    cfg, _, _, opener, waits = tk
    waits({})
    (tmp_path / "spec-7.md").write_text(f"# {TITLE}\n\n{line}\n", encoding="utf-8")
    call.tick(cfg, NOW, opener)
    assert "Items 4242." in opener.calls[0]["form"]["Twiml"]


def test_tick_forced_on_calls_for_a_pileup_of_the_last_60_minutes(tk):
    cfg, _, write_env, opener, waits = tk
    write_env(**{**call.env(cfg), "WB_CALL_MODE": "on"})
    state.write_json(state.home(cfg) / call.STATE, {"mode": "off", "since": None, "last_call": None})
    waits({"pushes": 1})
    pile = {"type": "pileup", "refs": ["7|" + "a" * 16], "priority": "max", "id": 1}
    write_log(cfg, [{**pile, "time": (NOW - dt.timedelta(minutes=61)).isoformat()}])
    assert call.tick(cfg, NOW, opener) == 0
    write_log(cfg, [{**pile, "time": (NOW - dt.timedelta(minutes=59)).isoformat()}])
    assert call.tick(cfg, NOW, opener) == 1


def test_check_a_forced_change_says_it_is_forced(cf):
    cfg, pushes, write_env = cf
    write_env(WB_CALL_MODE="on")
    call.check(cfg, NOW)
    assert pushes[0]["body"] == "WB_CALL_MODE forces the calls on."


def test_an_env_file_with_a_bom_keeps_its_first_key(cf, tmp_path):
    cfg, _, write_env = cf
    write_env()
    (tmp_path / "wb-call.env").write_bytes("\ufeffWB_CALL_MODE=on\n".encode("utf-8"))
    assert call.env(cfg) == {"WB_CALL_MODE": "on"}


# wb call test, 1 test call on demand

CALL_SID = "CA" + "0123456789abcdef" * 2
TEST_SAY = "Workbench test call. Press 1 or 2 to test the keypad, 9 to hang up."
TEST_GATHER = GATHER + "?test=1"
SAY_ERROR = "{}: the text must be 1 to 300 characters with no control character"
FILES = (call.STATE, pester.STATE, pester.LOG, events.FILE)


@pytest.fixture
def tt(tk):
    """tk with a pester state, a log line and an event line, and an opener that replies with CALL_SID."""
    cfg, pushes, write_env, opener, waits = tk
    waits({})
    write_log(cfg, [push_at(1, NOW - dt.timedelta(minutes=5))])
    (state.home(cfg) / events.FILE).write_text('{"v": 1}\n', encoding="utf-8")
    opener.reply = json.dumps({"sid": CALL_SID, "to": TO}).encode()
    return cfg, pushes, write_env, opener


def snapshot(cfg) -> dict:
    home = state.home(cfg)
    return {name: (home / name).read_bytes() if (home / name).exists() else None for name in FILES}


def wb_call(cfg, capsys, monkeypatch, opener, *args) -> tuple[int, str, str]:
    monkeypatch.setattr(call, "clock", lambda: NOW)
    monkeypatch.setattr(call.urllib.request, "urlopen", opener)
    code = main(["call", *args], cfg=cfg, personas={"roles": {}})
    out = capsys.readouterr()
    return code, out.out, out.err


def say(opener, n=0) -> ET.Element:
    g = gather(opener, n)
    assert g.attrib == {"numDigits": "1", "timeout": "10", "action": TEST_GATHER} and [e.tag for e in g] == ["Say"]
    return g[0]


MARK = "mark" + "er-7q"
MARK_HOST = "hostmark" + "-3z"


# AC 1: the command

def test_the_docs_state_call_test():
    from conftest import ROOT
    from wb import cli
    text = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    commands = text.split("\n## Commands\n", 1)[1].split("\n## ", 1)[0]
    row = next(line for line in text.splitlines() if line.startswith("| `call` |"))
    command = 'python -m wb call test [--say "<text>"]'
    assert f"\n{command}\n" in commands and command in cli.__doc__ and command in row
    for need in ("`call test`", "`--say`", "`WB_CALL_SAY_TEST`", "`call.test_gap_seconds`", "827b",  # AC 8
                 "`WB: CALL TEST sid=<sid>`", "`WB: CALL TEST TOO SOON`"):
        assert need in row, need
    assert "`call.test_gap_seconds`" in text.split("\n## Config\n", 1)[1].split("\n## ", 1)[0]
    config = (ROOT / "config" / "workbench.example.toml").read_text(encoding="utf-8")
    assert "# test_gap_seconds = 30" in config.split("\n[call]\n", 1)[1].split("\n[", 1)[0].splitlines()


@pytest.mark.parametrize("what", ["check", "tick"])
def test_say_only_with_test(tt, capsys, monkeypatch, what):
    cfg, _, _, opener = tt
    before = snapshot(cfg)
    assert wb_call(cfg, capsys, monkeypatch, opener, what, "--say", "x") == (2, "", "wb: call --say: only with test\n")
    assert opener.calls == [] and snapshot(cfg) == before


# AC 2: the call, whatever the mode, the quiet hours and pester.enabled

@pytest.mark.parametrize("case", ["off", "on", "auto", "bad mode", "quiet", "pester off", "last call", "no state"])
def test_call_test_places_1_call(tt, capsys, monkeypatch, case):
    cfg, _, write_env, opener = tt
    home = state.home(cfg)
    if case in ("off", "on", "auto", "bad mode"):
        write_env(**{**call.env(cfg), "WB_CALL_MODE": "x" if case == "bad mode" else case})
    if case == "quiet":
        cfg["pester"]["quiet"] = "00:00-23:59"
    if case == "pester off":
        cfg["pester"]["enabled"] = False
    if case == "last call":
        state.write_json(home / call.STATE, {"mode": "on", "since": None, "last_call": (NOW - dt.timedelta(minutes=5))
                                             .isoformat()})
    if case == "no state":
        (home / pester.STATE).unlink()
        (home / call.STATE).unlink()
    assert wb_call(cfg, capsys, monkeypatch, opener, "test") == (0, f"WB: CALL TEST sid={CALL_SID}\n", "")
    [c] = opener.calls
    assert c["form"]["To"] == TO and c["form"]["From"] == FROM and c["method"] == "POST"
    assert c["url"] == call.API.format(SID)
    assert say(opener).text == TEST_SAY


def test_call_test_a_missing_key_is_a_usage_error(tt, capsys, monkeypatch):
    cfg, _, write_env, opener = tt
    full = call.env(cfg)
    before = snapshot(cfg)
    for key in call.NEEDS:
        write_env(**{k: v for k, v in full.items() if k != key})
        assert wb_call(cfg, capsys, monkeypatch, opener, "test") == (2, "", f"wb: call.env_file has no {key}\n")
    assert opener.calls == [] and snapshot(cfg) == before


# AC 3: the TwiML

@pytest.mark.parametrize("base", [BASE, BASE + "/"])
@pytest.mark.parametrize("voice", [None, "Google.en-US-Chirp3-HD-Aoede"])
def test_call_test_twiml(tt, write_base, base, voice):
    cfg, _, write_env, opener = tt
    write_base(base)
    if voice:
        write_env(**call.env(cfg), WB_CALL_VOICE=voice)
    assert call.test(cfg, "a<&>\"'b", NOW, opener) == CALL_SID
    s = say(opener)
    assert s.text == "a<&>\"'b" and s.attrib == ({"voice": voice, "language": "en-US"} if voice else {})
    assert "a&lt;&amp;&gt;&quot;&apos;b" in opener.calls[0]["form"]["Twiml"]


@pytest.mark.parametrize("key,value", [("WB_VOICE_PUBLIC_BASE", "http://voice.example.invalid"),
                                       ("WB_VOICE_PUBLIC_BASE", BASE + "/?x=1"), ("WB_CALL_VOICE", "a b")])
def test_call_test_a_bad_base_or_voice_is_a_usage_error(tt, key, value):
    cfg, _, write_env, opener = tt
    write_env(**{**call.env(cfg), key: value})
    before = snapshot(cfg)
    with pytest.raises(UsageError, match=key):
        call.test(cfg, None, NOW, opener)
    assert opener.calls == [] and snapshot(cfg) == before


@pytest.mark.parametrize("base", ["https://[bad]", "https://[" + MARK_HOST + "/x"])
def test_call_test_a_malformed_base_is_a_usage_error(tt, capsys, monkeypatch, base):
    cfg, _, write_env, opener = tt
    write_env(**{**call.env(cfg), "WB_VOICE_PUBLIC_BASE": base})
    before = snapshot(cfg)
    assert wb_call(cfg, capsys, monkeypatch, opener, "test") == (
        2, "", "wb: WB_VOICE_PUBLIC_BASE must be an https URL with no query\n")
    assert opener.calls == [] and snapshot(cfg) == before


# AC 4: the text

@pytest.mark.parametrize("arg,env,text", [("from --say", "from the env", "from --say"),
                                          (None, "from the env", "from the env"), (None, "", TEST_SAY),
                                          (None, None, TEST_SAY), ("  " + "x" * 300 + " ", None, "x" * 300)])
def test_call_test_the_text_order(tt, arg, env, text):
    cfg, _, write_env, opener = tt
    if env is not None:
        write_env(**call.env(cfg), WB_CALL_SAY_TEST=env)
    call.test(cfg, arg, NOW, opener)
    assert say(opener).text == text




@pytest.mark.parametrize("source,text", [("--say", ""), ("--say", "   "), ("--say", MARK + "x" * 292),
                                         ("--say", MARK + "\tb"), ("--say", MARK + "\nb"), ("--say", MARK + "\x07"), ("--say", MARK + "\udcff"),
                                         ("WB_CALL_SAY_TEST", MARK + "x" * 292), ("WB_CALL_SAY_TEST", MARK + "\tb"),
                                         ("WB_CALL_SAY_TEST", MARK + "\x1b"), ("--say", MARK + "\ufffe"),
                                         ("--say", MARK + "\uffff"), ("WB_CALL_SAY_TEST", MARK + "\ufffe b"),
                                         ("WB_CALL_SAY_TEST", MARK + "\uffff")])
def test_call_test_a_bad_text_is_refused(tt, capsys, monkeypatch, source, text):
    cfg, _, write_env, opener = tt
    args = ["test", "--say", text] if source == "--say" else ["test"]
    write_env(**call.env(cfg), WB_CALL_SAY_TEST=MARK if source == "--say" else text)
    before = snapshot(cfg)
    assert wb_call(cfg, capsys, monkeypatch, opener, *args) == (2, "", "wb: " + SAY_ERROR.format(source) + "\n")
    assert opener.calls == [] and snapshot(cfg) == before


# AC 5: the gap

@pytest.mark.parametrize("seconds,placed", [(29, False), (30, True), (-5, False)])
def test_call_test_gap_of_30_seconds(tt, capsys, monkeypatch, seconds, placed):
    cfg, _, _, opener = tt
    path = state.home(cfg) / call.STATE
    state.write_json(path, {**call_state(cfg), "last_test": (NOW - dt.timedelta(seconds=seconds)).isoformat()})
    before = path.read_bytes()
    out = wb_call(cfg, capsys, monkeypatch, opener, "test")
    if placed:
        assert out[0] == 0 and len(opener.calls) == 1 and call_state(cfg)["last_test"] == NOW.isoformat()
    else:
        assert out == (1, "WB: CALL TEST TOO SOON\n", "") and opener.calls == [] and path.read_bytes() == before


@pytest.mark.parametrize("gap,last", [(0, NOW), (30, "not a time"), (30, NOW.replace(tzinfo=None)), (30, 7)])
def test_call_test_gap_off_or_last_test_unreadable(tt, gap, last):
    cfg, _, _, opener = tt
    cfg["call"]["test_gap_seconds"] = gap
    last = last.isoformat() if isinstance(last, dt.datetime) else last
    state.write_json(state.home(cfg) / call.STATE, {**call_state(cfg), "last_test": last})
    assert call.test(cfg, None, NOW, opener) == CALL_SID and len(opener.calls) == 1


@pytest.mark.parametrize("ago,placed", [(None, True), (5, False), (10 ** 9, False)])
def test_call_test_a_huge_gap(tt, capsys, monkeypatch, ago, placed):
    cfg, _, _, opener = tt
    cfg["call"]["test_gap_seconds"] = 2 ** 63 - 1  # over the largest timedelta
    path = state.home(cfg) / call.STATE
    if ago is not None:
        state.write_json(path, {**call_state(cfg), "last_test": (NOW - dt.timedelta(seconds=ago)).isoformat()})
    before = path.read_bytes()
    out = wb_call(cfg, capsys, monkeypatch, opener, "test")
    if placed:
        assert out == (0, f"WB: CALL TEST sid={CALL_SID}\n", "") and call_state(cfg)["last_test"] == NOW.isoformat()
    else:
        assert out == (1, "WB: CALL TEST TOO SOON\n", "") and opener.calls == [] and path.read_bytes() == before


@pytest.mark.parametrize("gap", [-1, True, 1.5, "30", None])
def test_call_test_a_bad_gap_is_a_usage_error(tt, gap):
    cfg, _, _, opener = tt
    cfg["call"]["test_gap_seconds"] = gap
    before = snapshot(cfg)
    with pytest.raises(UsageError) as e:
        call.test(cfg, None, NOW, opener)
    assert str(e.value) == "call.test_gap_seconds must be a whole number of 0 or more"
    assert opener.calls == [] and snapshot(cfg) == before


# AC 6: the state

@pytest.mark.parametrize("result", [201, 500])
def test_call_test_changes_only_last_test(tt, result):
    cfg, _, _, opener = tt
    opener.result = result
    before = snapshot(cfg)
    try:
        call.test(cfg, None, NOW, opener)
    except notify.Failed:
        assert result == 500
    after = snapshot(cfg)
    assert {k for k in FILES if after[k] != before[k]} == {call.STATE}
    assert json.loads(after[call.STATE]) == {**json.loads(before[call.STATE]), "last_test": NOW.isoformat()}


@pytest.mark.parametrize("text", ["null", "[1]", '"x"', "7"])
def test_call_test_a_call_state_not_an_object_is_refused(tt, capsys, monkeypatch, text):
    cfg, _, _, opener = tt
    (state.home(cfg) / call.STATE).write_text(text, encoding="utf-8")
    before = snapshot(cfg)
    code, out, err = wb_call(cfg, capsys, monkeypatch, opener, "test")
    assert (code, out) == (2, "") and err.startswith("wb: cannot read call state ") and "not a JSON object" in err
    assert opener.calls == [] and snapshot(cfg) == before


def test_call_test_with_no_call_state_writes_only_last_test(tt):
    cfg, _, _, opener = tt
    (state.home(cfg) / call.STATE).unlink()
    call.test(cfg, None, NOW, opener)
    assert call_state(cfg) == {"last_test": NOW.isoformat()}


# AC 7: the output

@pytest.mark.parametrize("reply", [b"not json", json.dumps({"sid": "XY" + "0" * 32}).encode(), b"{}", b"[1]",
                                   json.dumps({"sid": CALL_SID.upper()}).encode(),
                                   json.dumps({"sid": CALL_SID + "0"}).encode(), OSError("read"), b"[" * 60000])
def test_call_test_an_unknown_sid(tt, capsys, monkeypatch, reply):
    cfg, _, _, opener = tt
    opener.reply = reply
    assert wb_call(cfg, capsys, monkeypatch, opener, "test") == (0, "WB: CALL TEST sid=unknown\n", "")


@pytest.mark.parametrize("error,why", [(urllib.error.HTTPError("u", 500, "x", {}, None), "HTTP 500"),
                                       (urllib.error.URLError("x"), "URLError"), (503, "HTTP 503")])
def test_call_test_a_twilio_error_fails_with_no_push(tt, capsys, monkeypatch, error, why):
    cfg, pushes, _, opener = tt
    opener.result = error
    assert wb_call(cfg, capsys, monkeypatch, opener, "test") == (1, f"WB: CALL FAIL Twilio: {why}\n", "")
    assert pushes == [] and call_state(cfg)["last_test"] == NOW.isoformat()


def test_call_test_busy(tt, capsys, monkeypatch):
    cfg, _, _, opener = tt
    fd = os.open(state.home(cfg) / "call.flock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        state.lock_fd(fd)
        assert wb_call(cfg, capsys, monkeypatch, opener, "test") == (0, "WB: CALL BUSY\n", "")
    finally:
        state.unlock_fd(fd)
        os.close(fd)
    assert opener.calls == []


def test_call_test_prints_no_key_number_or_body(tt, capsys, monkeypatch):
    cfg, _, write_env, opener = tt
    marks = {k: "mk" + str(n) + "x" * 6 for n, k in enumerate(("TWILIO_ACCOUNT_SID", "TWILIO_API_KEY_SID",
                                                                 "TWILIO_API_KEY_SECRET", "WB_CALL_FROM", "WB_CALL_TO"))}
    write_env(**{**call.env(cfg), **marks})
    body = "mk" + "body" * 3
    opener.reply = json.dumps({"sid": body, "to": marks["WB_CALL_TO"]}).encode()
    seen = wb_call(cfg, capsys, monkeypatch, opener, "test")
    opener.result = urllib.error.HTTPError("u", 400, body, {}, io.BytesIO(body.encode()))
    cfg["call"]["test_gap_seconds"] = 0
    seen += wb_call(cfg, capsys, monkeypatch, opener, "test")
    assert seen[1] == "WB: CALL TEST sid=unknown\n" and seen[4] == "WB: CALL FAIL Twilio: HTTP 400\n"
    text = "".join(map(str, seen))
    for private in [*marks.values(), body, "api.twilio.com"]:
        assert private not in text


def test_call_test_keeps_place_for_tick(tt):
    cfg, _, _, opener = tt
    assert call.place(call.env(cfg), "<Response/>", opener) is None
    opener.result = 500
    assert call.place(call.env(cfg), "<Response/>", opener) == "HTTP 500"


@pytest.mark.parametrize("setting", [{}, {"WB_CALL_SAY_INTRO": "\t "}], ids=["unset", "blank"])
@pytest.mark.parametrize(("items", "action", "intro"), [
    (["7"], "7.0000000000000001", "1 wait, the oldest 2 h 0 min. Items 7."),
    (["7", "8", "9"], "7.0000000000000001,8.0000000000000002,9.0000000000000003",
     "3 waits, the oldest 2 h 0 min. Items 7, 8, 9."),
], ids=["one-wait", "three-waits"])
def test_no_intro_or_a_blank_intro_keeps_the_twiml(tk, setting, items, action, intro):
    cfg, _, _, _, _ = tk
    order = [{"item": item, "key": ref(n), "start": at(8).isoformat()} for n, item in enumerate(items, 1)]
    assert call.twiml(cfg, {**call.env(cfg), **setting}, order, NOW) == (
        '<Response><Pause length="1"/><Gather numDigits="1" timeout="10" '
        f'action="https://voice.example.invalid/wb-voice/twilio/gather?w={action}"><Say>{intro} '
        'Workbench. Press 1 to snooze for 1 hour, 2 to acknowledge, 9 to hang up.</Say></Gather></Response>'
    )
    assert call.INTRO == "{count} {waits}, the oldest {age}. Items {items}."


@pytest.mark.parametrize(("entries", "spoken"), [
    ([{}], "1 wait need you, the oldest 2 h 0 min. Items 4207! 1"),
    ([{}, {"item": "8"}, {"item": "9", "ado": 746, "start": at(5).isoformat()}],
     "3 waits need you, the oldest 5 h 0 min. Items 746, 4207, 4208! 3"),
], ids=["one-wait", "three-waits"])
def test_an_intro_fills_each_field(tk, entries, spoken):
    cfg, _, write_env, opener, waits = tk
    write_env(**call.env(cfg), WB_CALL_SAY_INTRO=(
        "  Hi! I'm the workbench! {count} {waits} need you, the oldest {age}. Items {items}! {count} {{x}}  "
    ))
    waits(*entries)
    assert call.tick(cfg, NOW, opener) == 1
    assert gather(opener)[0].text == f"Hi! I'm the workbench! {spoken} {{x}} {call.MENU}"


@pytest.mark.parametrize("template", [
    "x" * 301, "a\tb", "{other}", "{}", "{0}", "{count.real}", "{items[0]}",
    "{count!r}", "{age:>9}", "{count:}", "a { b", "a } b", "{count:{age}}",
], ids=[
    "length", "control", "unknown", "empty", "index", "attribute", "subscript",
    "conversion", "format", "empty-format", "left-brace", "right-brace", "nested-format",
])
def test_a_bad_intro_is_a_usage_error_with_no_call(tk, template):
    cfg, _, write_env, opener, waits = tk
    write_env(**call.env(cfg), WB_CALL_SAY_INTRO=template)
    waits({})
    last_call = at(8).isoformat()
    path = state.home(cfg) / call.STATE
    state.write_json(path, {**call_state(cfg), "last_call": last_call})
    before = path.read_bytes()
    with pytest.raises(UsageError) as error:
        call.tick(cfg, NOW, opener)
    assert str(error.value) == (
        "WB_CALL_SAY_INTRO: the template must be 1 to 300 characters with no control character "
        "and only the fields {count}, {waits}, {age} and {items}"
    )
    assert opener.calls == [] and path.read_bytes() == before


def test_an_intro_of_300_characters_is_said(tk):
    cfg, _, write_env, opener, waits = tk
    write_env(**call.env(cfg), WB_CALL_SAY_INTRO="x" * 300)
    waits({})
    assert call.tick(cfg, NOW, opener) == 1
    assert gather(opener)[0].text == "x" * 300 + f" {call.MENU}"


def test_an_intro_is_escaped(tk):
    cfg, _, write_env, opener, waits = tk
    write_env(**call.env(cfg), WB_CALL_SAY_INTRO='a < b & "c":')
    waits({})
    assert call.tick(cfg, NOW, opener) == 1
    assert 'a &lt; b &amp; "c":' in opener.calls[0]["form"]["Twiml"]
    assert gather(opener)[0].text == f'a < b & "c": {call.MENU}'


# call.answer_pause_seconds, a short pause before the first words of a call

@pytest.mark.parametrize("setting,length", [(None, "1"), (0, None), (3, "3"), (5, "5")],
                         ids=["default", "zero", "three", "five"])
def test_tick_pauses_before_the_gather(tk, setting, length):
    cfg, _, _, opener, waits = tk
    if setting is not None:
        cfg["call"]["answer_pause_seconds"] = setting
    waits({"key": ref(1)})
    assert call.tick(cfg, NOW, opener) == 1
    body = opener.calls[0]["form"]["Twiml"]
    root = ET.fromstring(body)
    assert root.tag == "Response"
    if length is None:
        assert [e.tag for e in root] == ["Gather"]
        g = root[0]
        assert body == (
            f'<Response><Gather numDigits="1" timeout="10" action="{GATHER}?w=7.{ref(1)}">'
            f'<Say>1 wait, the oldest 2 h 0 min. Items 4207. {call.MENU}</Say></Gather></Response>'
        )
    else:
        assert [e.tag for e in root] == ["Pause", "Gather"]
        assert root[0].attrib == {"length": length} and list(root[0]) == [] and root[0].text is None
        g = root[1]
    assert g.attrib == {"numDigits": "1", "timeout": "10", "action": f"{GATHER}?w=7.{ref(1)}"}
    assert [e.tag for e in g] == ["Say"] and g[0].attrib == {}
    assert g[0].text == f"1 wait, the oldest 2 h 0 min. Items 4207. {call.MENU}"


def test_pause_seconds_defaults_with_no_call_table():
    assert call.pause_seconds({}) == 1


@pytest.mark.parametrize("setting,length", [(None, "1"), (0, None), (3, "3"), (5, "5")],
                         ids=["default", "zero", "three", "five"])
def test_call_test_pauses_before_the_gather(tt, setting, length):
    cfg, _, _, opener = tt
    if setting is not None:
        cfg["call"]["answer_pause_seconds"] = setting
    assert call.test(cfg, None, NOW, opener) == CALL_SID
    body = opener.calls[0]["form"]["Twiml"]
    root = ET.fromstring(body)
    assert root.tag == "Response"
    if length is None:
        assert [e.tag for e in root] == ["Gather"]
        g = root[0]
        assert body == (
            f'<Response><Gather numDigits="1" timeout="10" action="{TEST_GATHER}">'
            f'<Say>{TEST_SAY}</Say></Gather></Response>'
        )
    else:
        assert [e.tag for e in root] == ["Pause", "Gather"]
        assert root[0].attrib == {"length": length} and list(root[0]) == [] and root[0].text is None
        g = root[1]
    assert g.attrib == {"numDigits": "1", "timeout": "10", "action": TEST_GATHER}
    assert [e.tag for e in g] == ["Say"] and g[0].attrib == {} and g[0].text == TEST_SAY


PAUSE_ERROR = "call.answer_pause_seconds must be a whole number from 0 to 5"
BAD_PAUSES = [-1, 6, 1.5, 1.0, True, False, "1", None]


def state_tree(cfg) -> dict[str, bytes]:
    home = state.home(cfg)
    return {p.relative_to(home).as_posix(): p.read_bytes() for p in sorted(home.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("value", BAD_PAUSES)
def test_tick_a_bad_pause_is_a_usage_error(tt, value):
    cfg, _, _, opener = tt
    cfg["call"]["answer_pause_seconds"] = value
    before = state_tree(cfg)
    with pytest.raises(UsageError) as e:
        call.tick(cfg, NOW, opener)
    assert str(e.value) == PAUSE_ERROR
    assert opener.calls == [] and state_tree(cfg) == before and not (state.home(cfg) / "call.flock").exists()


@pytest.mark.parametrize("value", BAD_PAUSES)
def test_tick_a_bad_pause_with_no_due_wait_is_a_usage_error(tk, value):
    cfg, _, _, opener, _ = tk
    cfg["call"]["answer_pause_seconds"] = value
    before = state_tree(cfg)
    with pytest.raises(UsageError) as e:
        call.tick(cfg, NOW, opener)
    assert str(e.value) == PAUSE_ERROR
    assert opener.calls == [] and state_tree(cfg) == before and not (state.home(cfg) / "call.flock").exists()


@pytest.mark.parametrize("value", BAD_PAUSES)
def test_call_test_a_bad_pause_is_a_usage_error(tt, value):
    cfg, _, _, opener = tt
    cfg["call"]["answer_pause_seconds"] = value
    before = state_tree(cfg)
    with pytest.raises(UsageError) as e:
        call.test(cfg, None, NOW, opener)
    assert str(e.value) == PAUSE_ERROR
    assert opener.calls == [] and state_tree(cfg) == before and not (state.home(cfg) / "call.flock").exists()


@pytest.mark.parametrize("cmd", ["tick", "test"])
@pytest.mark.parametrize("value", [-1, 6, 1.5, True, "1"])
def test_main_call_a_bad_pause_exits_2(tt, capsys, monkeypatch, cmd, value):
    cfg, _, _, opener = tt
    cfg["call"]["answer_pause_seconds"] = value
    before = state_tree(cfg)
    assert wb_call(cfg, capsys, monkeypatch, opener, cmd) == (2, "", f"wb: {PAUSE_ERROR}\n")
    assert opener.calls == [] and state_tree(cfg) == before and not (state.home(cfg) / "call.flock").exists()


def test_twiml_a_bad_pause_is_a_usage_error(tk):
    cfg, _, _, _, _ = tk
    cfg["call"]["answer_pause_seconds"] = 6
    order = [{"item": "7", "key": ref(1), "start": at(8).isoformat()}]
    with pytest.raises(UsageError) as e:
        call.twiml(cfg, call.env(cfg), order, NOW)
    assert str(e.value) == PAUSE_ERROR


def test_check_does_not_read_answer_pause_seconds(cf):
    cfg, _, _ = cf
    cfg["call"]["answer_pause_seconds"] = 99
    assert call.check(cfg, NOW) == "off"
