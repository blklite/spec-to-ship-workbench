"""the budget stop. Tests at 79, 80, 99 and 100 percent of
a limit, and 1 unpriced step. The fixture spec gives $40, 2 hours and 2 rounds;
the example config alerts at 80 percent and stops at 100."""

from __future__ import annotations

import pytest

from wb import machine, state, tracker
from wb_fakes import HEAD, ONE_DOLLAR, reply, start

GO = "SPEC-CHECK 7: GO"
QUESTIONS = "SPEC-CHECK 7: QUESTIONS - 1 questions"
HOURS = 2 * 3600


@pytest.fixture
def item(tmp_path, monkeypatch):
    return start(tmp_path, monkeypatch)


def preset(cfg, **values):
    st = state.load(cfg, "7")
    st.update(values)
    state.save(cfg, st)


def alerts(cfg):
    return [c["text"] for c in tracker.make(cfg).get("7")["comments"] if c["text"].startswith("Budget alert")]


def run(item):
    cfg, personas, _ = item
    return machine.run_next(cfg, personas, "7")


@pytest.mark.parametrize("usd,alerted", [(31.6, False), (32.0, True)])
def test_the_dollar_alert_at_80_percent(item, usd, alerted):
    cfg, _, r = item
    preset(cfg, usd=usd)
    r.add("spec-checker", QUESTIONS)
    run(item)
    assert len(alerts(cfg)) == (1 if alerted else 0)


@pytest.mark.parametrize("seconds,alerted", [(0.79 * HOURS, False), (0.80 * HOURS, True)])
def test_the_time_alert_at_80_percent(item, seconds, alerted):
    cfg, _, r = item
    preset(cfg, seconds=seconds)
    r.add("spec-checker", QUESTIONS)
    run(item)
    assert len(alerts(cfg)) == (1 if alerted else 0)


def test_the_alert_is_1_comment(item):
    cfg, _, r = item
    preset(cfg, usd=31.5)
    r.add("spec-checker", reply("not ok", ONE_DOLLAR), reply(QUESTIONS, ONE_DOLLAR))
    st = run(item)
    assert st["usd"] == pytest.approx(33.5)
    assert len(alerts(cfg)) == 1 and "dollars" in alerts(cfg)[0]


@pytest.mark.parametrize("usd,stops", [(39.6, False), (40.0, True)])
def test_the_dollar_stop_at_100_percent(item, usd, stops):
    cfg, _, r = item
    preset(cfg, usd=usd)
    r.add("spec-checker", QUESTIONS)
    st = run(item)
    assert (len(r.calls), st["question"]["case"]) == ((0, 1) if stops else (1, 2))


@pytest.mark.parametrize("seconds,stops", [(0.99 * HOURS, False), (1.00 * HOURS, True)])
def test_the_time_stop_at_100_percent(item, seconds, stops):
    cfg, _, r = item
    preset(cfg, seconds=seconds)
    r.add("spec-checker", QUESTIONS)
    st = run(item)
    assert (len(r.calls), st["question"]["case"]) == ((0, 1) if stops else (1, 2))


def test_the_stop_is_checked_before_each_step(item):
    cfg, _, r = item
    preset(cfg, usd=39.5)
    r.add("spec-checker", reply(GO, ONE_DOLLAR))
    st = run(item)
    assert len(r.calls) == 1 and st["stage"] == "build"
    assert (st["status"], st["question"]["case"]) == ("waiting", 1)
    assert "$40.50 of its $40" in st["question"]["text"]
    assert tracker.make(cfg).get("7")["state"] == "Waiting for Owner"


def test_the_step_time_limit_is_the_smaller_of_the_config_and_the_time_left(item):
    cfg, _, r = item
    r.add("spec-checker", QUESTIONS)
    run(item)
    assert r.calls[-1][1] == cfg["steps"]["max_seconds"]
    preset(cfg, seconds=HOURS - 100, status="running", question=None)
    run(item)
    assert 99 < r.calls[-1][1] <= 100


def test_an_unpriced_step_waits(item):
    cfg, _, r = item
    r.add("spec-checker", reply(GO, ONE_DOLLAR, model="fake-model"))
    st = run(item)
    assert st["steps"][-1]["usd"] == "unpriced"
    assert (st["stage"], st["status"], st["question"]["case"]) == ("build", "waiting", 1)
    assert "unpriced" in st["question"]["text"] and st["usd"] == 0
    assert len(r.calls) == 1


def test_an_unpriced_last_step_waits_before_ready(item):
    cfg, personas, r = item
    r.add("spec-checker", GO).add("builder", "BUILD: READY " + HEAD)
    r.add("second-reviewer", "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)")
    r.add("reviewer", reply("REVIEW: CLOSE", ONE_DOLLAR, model="fake-model"))  # the reviewer runs last
    st = run(item)
    assert (st["stage"], st["status"], st["question"]["case"]) == ("delivery", "waiting", 1)
    st.update(status="running", question=None)  # what wb answer does
    state.save(cfg, st)
    assert run(item)["status"] == "ready" and len(r.calls) == 4


def test_the_item_time_is_the_wall_clock_of_run_next(item):
    cfg, personas, r = item
    r.add("spec-checker", GO).add("builder", "BUILD: BLOCKED - x")
    ticks = iter([1000.0, 1100.0, 1350.0])
    st = machine.run_next(cfg, personas, "7", clock=lambda: next(ticks))
    assert st["seconds"] == pytest.approx(350.0)
    assert sum(s["seconds"] for s in st["steps"]) < 350


# the save of a finished step holds its charge


class Death(Exception):
    """A death of the process: no code of the workbench catches it."""


def die_at_step_end(monkeypatch, times: int = 1) -> list:
    """events.append raises Death at the next `times` step_end events; returns the steps of those events."""
    from wb import events
    real, died = events.append, []

    def append(cfg, kind, item_id, **data):
        if kind == "step_end" and len(died) < times:
            died.append(data["step"])
            raise Death(kind)
        return real(cfg, kind, item_id, **data)
    monkeypatch.setattr(events, "append", append)
    return died


def priced(steps) -> float:
    return sum(s["usd"] for s in steps if isinstance(s["usd"], (int, float)))


def test_a_death_at_step_end_keeps_the_charge(item, monkeypatch):
    cfg, personas, r = item
    r.add("spec-checker", reply(GO, ONE_DOLLAR))
    die_at_step_end(monkeypatch)
    ticks = iter([1000.0, 1100.0])
    with pytest.raises(Death):
        machine.run_next(cfg, personas, "7", clock=lambda: next(ticks))
    st = state.load(cfg, "7")
    assert [s["usd"] for s in st["steps"]] == [1.0] and st["open_step"] is None
    assert st["usd"] == pytest.approx(1.0)
    assert st["seconds"] == pytest.approx(100.0)


def test_2_deaths_and_resumes_charge_each_step_once(item, monkeypatch):
    cfg, personas, r = item
    r.add("spec-checker", reply(GO, ONE_DOLLAR)).add("builder", reply("BUILD: READY " + HEAD, ONE_DOLLAR))
    r.add("reviewer", reply("REVIEW: CLOSE", ONE_DOLLAR))
    r.add("second-reviewer", reply("CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)", ONE_DOLLAR))
    died = die_at_step_end(monkeypatch, times=2)
    for _ in range(2):
        with pytest.raises(Death):
            machine.run_next(cfg, personas, "7")
        st = state.load(cfg, "7")
        assert st["usd"] == pytest.approx(priced(st["steps"]))
    st = machine.run_next(cfg, personas, "7")  # the steps after the 2 deaths end with no death
    assert len(died) == 2 and len(st["steps"]) > 2 and st["status"] == "ready"
    assert st["usd"] == pytest.approx(priced(st["steps"])) and priced(st["steps"]) >= 3
    assert state.load(cfg, "7")["usd"] == pytest.approx(priced(st["steps"]))


def test_a_failed_save_of_the_step_keeps_the_open_step_and_the_old_totals(item, monkeypatch):
    cfg, personas, r = item
    r.add("spec-checker", reply(GO, ONE_DOLLAR))
    preset(cfg, usd=2.5, seconds=40.0)
    real = state.save

    def save(cfg, st):
        if st["steps"] and st["open_step"] is None:  # the save that ends the first step
            raise Death("save")
        real(cfg, st)
    monkeypatch.setattr(state, "save", save)
    with pytest.raises(Death):
        machine.run_next(cfg, personas, "7")
    monkeypatch.setattr(state, "save", real)
    st = state.load(cfg, "7")
    assert (st["usd"], st["seconds"], st["steps"]) == (2.5, 40.0, []) and st["open_step"]["n"] == 1
    st = machine.run_next(cfg, personas, "7")
    first = st["steps"][0]
    assert (first["status"], first["reason"], first["usd"]) == ("FAILED", "interrupted", None)
    assert st["usd"] == pytest.approx(2.5 + priced(st["steps"]))


# a falsy charge runs too; a fallback step is charged in the same save


class FalsyCharge:
    """A charge callable that is false in a test of truth: run_one must call it all the same."""

    def __init__(self, st):
        self.st, self.calls = st, []

    def __bool__(self):
        return False

    def __call__(self, step):
        self.calls.append(step["n"])
        self.st["usd"] += step["usd"]


def test_run_one_calls_a_supplied_charge_that_is_false_once_before_the_save(item):
    cfg, _, r = item
    r.add("spec-checker", reply(GO, ONE_DOLLAR))
    st = state.load(cfg, "7")
    charge = FalsyCharge(st)
    machine.run_one(cfg, tracker.make(cfg), st, "spec-checker", "fake-spec-checker", charge=charge)
    assert charge.calls == [1]
    assert state.load(cfg, "7")["usd"] == pytest.approx(1.0)


def test_a_death_at_the_step_end_of_a_fallback_build_keeps_its_charge(tmp_path, monkeypatch):
    from test_wb_builders import FALLS, NEON, neon_item
    from wb import events
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    r.add("spec-checker", reply(GO, ONE_DOLLAR))
    neon.add(**FALLS["failed"][0])  # the Neon build fails: it falls back, and its 0.5 dollars stay
    real = events.append

    def append(cfg_, kind, item_id, **data):
        if kind == "step_end" and data["role"] == "builder":
            raise Death(kind)
        return real(cfg_, kind, item_id, **data)
    monkeypatch.setattr(events, "append", append)
    ticks = iter([1000.0, 1100.0, 1350.0])
    with pytest.raises(Death):
        machine.run_next(cfg, personas, "7", clock=lambda: next(ticks))
    st = state.load(cfg, "7")
    build = st["steps"][-1]
    assert (build["runner"], build["fallback"], build["usd"]) == (NEON, FALLS["failed"][1], 0.5)
    assert st["open_step"] is None
    assert st["usd"] == pytest.approx(1.5)
    assert st["seconds"] == pytest.approx(350.0)


# each ready and wait event of run-next finds its state saved

CLEAN = "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"


@pytest.mark.parametrize("case, kind, status", [("ready", "ready", "ready"), ("blocked", "wait", "waiting"),
                                                ("budget", "wait", "waiting"), ("unpriced", "wait", "waiting")])
def test_each_ready_and_wait_event_finds_its_state_saved(item, monkeypatch, case, kind, status):
    from wb import events
    cfg, _, r = item
    if case == "budget":
        preset(cfg, usd=40.0)
    r.add("spec-checker", GO).add("builder", "BUILD: BLOCKED - x" if case == "blocked" else "BUILD: READY " + HEAD)
    r.add("reviewer", "REVIEW: CLOSE")
    r.add("second-reviewer", reply(CLEAN, ONE_DOLLAR, model="fake-model") if case == "unpriced" else CLEAN)
    real, seen = events.append, []

    def append(c, k, item_id, **data):
        if k in ("ready", "wait"):
            st = state.load(c, item_id)
            q = st["question"] or {}
            same = (q.get("case"), q.get("text")) == (data.get("case"), data.get("text"))
            seen.append((k, st["status"]) + ((same,) if k == "wait" else ()))
        return real(c, k, item_id, **data)
    monkeypatch.setattr(events, "append", append)
    st = run(item)
    assert seen == [(kind, status) + (True,) * (kind == "wait")]
    assert st["status"] == status


@pytest.mark.parametrize("case", ["blocked", "unpriced"])
def test_an_answer_at_the_wait_event_survives_the_later_save_of_run_next(item, monkeypatch, tmp_path, case):
    """The second review: wait saves before it publishes, and run-next saves again after; an answer that
    the wait event starts waits for that later save, then is stored, and no save of run-next overwrites it."""
    import threading

    from wb import events
    cfg, _, r = item
    r.add("spec-checker", GO).add("builder", "BUILD: BLOCKED - x" if case == "blocked" else "BUILD: READY " + HEAD)
    r.add("reviewer", "REVIEW: CLOSE")
    r.add("second-reviewer", reply(CLEAN, ONE_DOLLAR, model="fake-model") if case == "unpriced" else CLEAN)
    (tmp_path / "answer.md").write_text("go on", encoding="utf-8")
    real, answers = events.append, []
    threads = []

    def append(c, k, item_id, **data):
        if k == "wait":  # an observer of the wait answers at once
            t = threading.Thread(target=lambda: answers.append(machine.answer(c, item_id, str(tmp_path / "answer.md"))))
            t.start()
            t.join(0.5)  # with no lock the answer ends here, before the later save of run-next
            threads.append(t)
        return real(c, k, item_id, **data)
    monkeypatch.setattr(events, "append", append)
    run(item)
    for t in threads:
        t.join(10)
    assert answers == [None]
    st = state.load(cfg, "7")
    assert (st["status"], st["question"], len(st["answers"])) == ("running", None, 1)


@pytest.mark.parametrize("case", ["blocked", "unpriced", "budget", "guard", "high"])
def test_each_save_of_a_wait_in_run_next_holds_the_answer_lock(item, monkeypatch, case):
    """The rule of the test above, with no race: run-next saves each waiting state, the save of wait and the later
    save of the caller, under answer.flock."""
    import os

    from runner import config
    cfg, _, r = item
    if case == "budget":
        preset(cfg, usd=40.0)
    if case == "high":
        preset(cfg, tier="High")
    if case == "guard":
        monkeypatch.setattr(config, "guard", lambda runner_cfg: True)
        monkeypatch.setattr(machine, "guard_stop", lambda cfg, st, what, extra=(): "the guard stops it")
    r.add("spec-checker", GO).add("builder", "BUILD: BLOCKED - x" if case == "blocked" else "BUILD: READY " + HEAD)
    r.add("reviewer", "REVIEW: CLOSE")
    r.add("second-reviewer", reply(CLEAN, ONE_DOLLAR, model="fake-model") if case == "unpriced" else CLEAN)
    real, held = state.save, []

    def save(c, st):
        if st["status"] == "waiting":
            fd = os.open(state.item_dir(c, st["id"]) / "answer.flock", os.O_RDWR | os.O_CREAT, 0o600)
            try:
                state.lock_fd(fd, wait=False)
                state.unlock_fd(fd)
                held.append(False)
            except (BlockingIOError, PermissionError):
                held.append(True)
            finally:
                os.close(fd)
        return real(c, st)
    monkeypatch.setattr(state, "save", save)
    st = run(item)
    text = {"blocked": "The build stopped", "unpriced": "is unpriced", "budget": "", "guard": "the guard stops it",
            "high": "is High tier"}[case]
    assert st["status"] == "waiting" and text in st["question"]["text"] and st["question"].get("budget") == (
        True if case == "budget" else None)
    assert len(held) >= 2 and all(held), held  # the save of wait, then the save of run-next
