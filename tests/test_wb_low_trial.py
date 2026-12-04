"""the Codex builder trial. The first build of a Low item runs on low_runner while its trial is open,
no runner of adapter codex has a quota stop and none holds an open build; Opus takes a failed build."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from test_wb_machine import happy, put
from wb import machine, state
from wb_fakes import GOOD_SPEC_TEXT, HEAD, make_cfg, start

CODEX = "codex-build"
CHECK = "codex-check"  # the second reviewer: the same account
NEON = "neon-build"


def low_setup(tmp_path, items=10):
    """A config whose builder has low_runner codex-build (cap items), option_runner neon-build and the open #714
    trial fake-small; codex-check is a second runner of adapter codex."""
    cfg, personas = make_cfg(tmp_path)
    for name in (CODEX, CHECK):
        cfg["runners"][name] = {"adapter": "codex", "model": "m"}
    cfg["runners"][NEON] = dict(cfg["runners"]["fake-builder"])
    cfg["runners"]["fake-small"] = dict(cfg["runners"]["fake-builder"])
    personas["roles"]["builder"].update(low_runner=CODEX, low_runner_items=items, option_runner=NEON,
                                        small_runner="fake-small", small_runner_items=10)
    state.home(cfg).mkdir(parents=True, exist_ok=True)
    return cfg, personas


def choice(cfg, personas, item_id="7", **fields):
    return machine.builder_runner(cfg, personas, put(cfg, item_id, runner=None, **fields), "builder")


def stop_quota(cfg, runner, minutes=60):
    until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=minutes)
    machine.quota_file(cfg, runner).write_text(json.dumps({"until": until.isoformat()}), encoding="utf-8")


# --- AC 1: the order ---

@pytest.mark.parametrize("size", ["Small", "Medium"])
def test_order_the_first_build_of_a_low_item_goes_to_low_runner(tmp_path, size):
    cfg, personas = low_setup(tmp_path)
    assert choice(cfg, personas, size=size) == CODEX
    assert machine.low_trial(cfg, personas, "7") == "open"


def test_order_a_medium_or_high_item_never_goes_to_low_runner(tmp_path):
    cfg, personas = low_setup(tmp_path)
    assert choice(cfg, personas, tier="Medium") == NEON
    assert choice(cfg, personas, tier="High") == "fake-builder"
    assert choice(cfg, personas, tier="Medium", size="Medium") == NEON


def test_order_a_later_build_takes_the_role_map(tmp_path):
    cfg, personas = low_setup(tmp_path)
    assert machine.builder_runner(cfg, personas, put(cfg, "7", runner=CODEX), "builder") == "fake-builder"
    assert machine.builder_runner(cfg, personas, put(cfg, "8", runner=NEON), "builder") == "fake-builder"
    st = put(cfg, "9", runner=None)
    for role in ("rework", "reviewer", "second-reviewer", "spec-checker"):
        assert machine.builder_runner(cfg, personas, st, role) == f"fake-{role}"


def test_order_a_full_trial_takes_the_next_choice(tmp_path):
    cfg, personas = low_setup(tmp_path, items=2)
    put(cfg, "c1", runner=CODEX)
    assert choice(cfg, personas) == CODEX  # 1 of 2
    put(cfg, "c2", runner=CODEX)
    assert machine.low_trial(cfg, personas, "7") == "full"
    assert choice(cfg, personas) == NEON
    assert machine.low_trial(cfg, personas, "c2") == "open"  # the item itself does not count


@pytest.mark.parametrize("rounds,limit", [(4, 9), (2, 2)])
def test_order_a_stopped_trial_takes_the_next_choice(tmp_path, rounds, limit):
    cfg, personas = low_setup(tmp_path)
    put(cfg, "c1", runner=CODEX, rounds=rounds, limit=limit)
    assert machine.low_trial(cfg, personas, "7") == "stopped"
    assert choice(cfg, personas) == NEON


@pytest.mark.parametrize("runner", [CODEX, CHECK])
def test_order_1_open_build_on_any_codex_runner_takes_the_next_choice(tmp_path, runner):
    cfg, personas = low_setup(tmp_path)
    put(cfg, "done", runner=CODEX)  # a finished build is no load
    put(cfg, "neon", runner=NEON, running=True)  # an open build on a runner of another adapter is no load
    assert choice(cfg, personas) == CODEX
    put(cfg, "open", runner=runner, running=True)
    assert choice(cfg, personas) == NEON


@pytest.mark.parametrize("runner", [CODEX, CHECK])
def test_order_a_quota_stop_of_any_codex_runner_takes_the_next_choice(tmp_path, runner):
    cfg, personas = low_setup(tmp_path)
    stop_quota(cfg, "fake-small")  # a runner of another adapter: no stop of the Codex trial
    assert choice(cfg, personas) == CODEX
    stop_quota(cfg, runner, minutes=-1)  # a stop that is over
    assert choice(cfg, personas) == CODEX
    stop_quota(cfg, runner)
    assert choice(cfg, personas) == NEON


def test_order_with_no_low_runner_as_before(tmp_path):
    cfg, personas = low_setup(tmp_path)
    del personas["roles"]["builder"]["low_runner"], personas["roles"]["builder"]["low_runner_items"]
    assert choice(cfg, personas) == NEON
    del personas["roles"]["builder"]["option_runner"]
    assert choice(cfg, personas) == "fake-small"


def test_order_with_no_cap_the_trial_stays_open(tmp_path):
    cfg, personas = low_setup(tmp_path)
    del personas["roles"]["builder"]["low_runner_items"]
    put(cfg, "c1", runner=CODEX, rounds=9, limit=9)
    assert machine.low_trial(cfg, personas, "7") == "open"
    assert choice(cfg, personas) == CODEX


# --- AC 2: 1 trial per item, the fallback, the lock ---

SELF = "SELF-CHECK: 9 of 10 mutants killed, 1 survived, by builder"
GOOD = f"Built.\n\n{SELF}\n\nBUILD: READY {HEAD}"


class Codex:
    """The fake steps of codex-build: each takes the next (status, reply, reason) of the queue and writes reply.txt
    to its run folder; other runners run as before."""

    def __init__(self, monkeypatch):
        self.queue, self.prompts = [], []
        inner = machine.run_step

        def step(folder, prompt, timeout, runner, out, *, cfg=None):
            if runner != CODEX:
                return inner(folder, prompt, timeout, runner, out, cfg=cfg)
            self.prompts.append(Path(prompt).read_text(encoding="utf-8"))
            status, text, reason = self.queue.pop(0)
            text = text.replace(HEAD, machine.head(folder) or "")
            (Path(out) / "reply.txt").write_text(text, encoding="utf-8")
            return {"status": status, "last_line": text.splitlines()[-1] if status == "OK" else None,
                    "reason": reason, "usd": 0.5, "seconds": 1.0, "end": "2026-11-22T10:00:00Z",
                    "quota_resets_at": None, "run_folder": str(out)}

        monkeypatch.setattr(machine, "run_step", step)

    def add(self, status="OK", text=GOOD, reason="ok") -> "Codex":
        self.queue.append((status, text, reason))
        return self


def low_item(tmp_path, monkeypatch, item_id="7", tier="Low"):
    """An item after intake, Low tier and Small size, whose builder has low_runner codex-build (cap 10) and the
    #714 trial fake-small (cap 10): (cfg, personas, replies, codex)."""
    cfg, personas, r = start(tmp_path, monkeypatch, item_id,
                             spec_text=GOOD_SPEC_TEXT.replace("**Tier:** Medium", f"**Tier:** {tier}"))
    cfg["runners"][CODEX] = {"adapter": "codex", "model": "m", "guard": False}
    cfg["runners"]["fake-small"] = dict(cfg["runners"]["fake-builder"])
    personas["roles"]["builder"].update(low_runner=CODEX, low_runner_items=10, small_runner="fake-small",
                                        small_runner_items=10)
    return cfg, personas, r, Codex(monkeypatch)


def builders(st):
    return [(s["runner"], s.get("fallback")) for s in st["steps"] if s["role"] == "builder"]


def caps(personas, low, small):
    personas["roles"]["builder"].update(low_runner_items=low, small_runner_items=small)


FALLS = {
    "failed": (dict(status="FAILED", reason="exit 1"), "FAILED: exit 1"),
    "timeout": (dict(status="TIMEOUT", reason="the time limit"), "TIMEOUT: the time limit"),
    "blocked": (dict(text="A question.\nA) yes\nB) no\nBUILD: BLOCKED - a question"), "BLOCKED"),
    "not ready": (dict(text=f"Built.\n\nBUILD: READY {HEAD}"), "not READY: no SELF-CHECK line with k + s = n"),
}


@pytest.mark.parametrize("case", list(FALLS))
def test_one_trial_a_codex_item_that_falls_back_counts_1_in_the_codex_trial_and_0_in_the_sonnet_trial(
        tmp_path, monkeypatch, case):
    cfg, personas, r, codex = low_item(tmp_path, monkeypatch)
    args, why = FALLS[case]
    codex.add(**args)
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    assert builders(st) == [(CODEX, why), ("fake-builder", None)]
    caps(personas, 1, 1)
    assert machine.low_trial(cfg, personas, "other") == "full"  # 1 Codex trial item
    assert machine.trial(cfg, personas, "other") == "open"  # 0 Sonnet trial items


def test_one_trial_a_ready_codex_build_goes_to_review_and_keeps_the_trial(tmp_path, monkeypatch):
    cfg, personas, r, codex = low_item(tmp_path, monkeypatch)
    codex.add()
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"]) == ("delivery", "ready") and builders(st) == [(CODEX, None)]
    caps(personas, 1, 1)
    assert machine.low_trial(cfg, personas, "other") == "full"
    assert machine.trial(cfg, personas, "other") == "open"


def test_one_trial_a_sonnet_item_or_a_later_codex_build_counts_0_in_the_codex_trial(tmp_path):
    cfg, personas = low_setup(tmp_path, items=1)
    s1 = put(cfg, "s1", runner="fake-small")
    later = put(cfg, "o1", runner="fake-builder")  # first built on the role map, then 1 build on codex-build
    later["steps"].append({"n": 2, "stage": "build", "role": "builder", "runner": CODEX, "run_folder": "x"})
    state.save(cfg, later)
    assert machine.low_trial(cfg, personas, "other") == "open"
    assert machine.trial(cfg, personas, "other") == "open" and s1["id"] == "s1"
    put(cfg, "c1", runner=CODEX, running=True)  # an open first build counts
    assert machine.low_trial(cfg, personas, "other") == "full"


def test_one_trial_an_interrupted_codex_build_falls_back(tmp_path, monkeypatch):
    cfg, personas, r, codex = low_item(tmp_path, monkeypatch)
    st = state.load(cfg, "7")
    st.update(stage="build", open_step={"n": 2, "stage": "build", "role": "builder", "runner": CODEX,
                                        "run_folder": str(tmp_path / "x"), "head_before": None, "start": "x"})
    state.save(cfg, st)
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert builders(st) == [(CODEX, "FAILED: interrupted"), ("fake-builder", None)]
    assert st["status"] == "ready" and st["retried"] is False


def test_one_trial_a_codex_build_prompt_ends_its_inputs_block_with_the_step_notes(tmp_path, monkeypatch):
    cfg, personas, r, codex = low_item(tmp_path, monkeypatch)
    codex.add(status="FAILED", reason="exit 1")
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    head = codex.prompts[0].split("\n\n", 2)[1]
    assert head.splitlines()[-3:] == list(machine.STEP_NOTES)
    opus = (Path(st["steps"][2]["run_folder"]) / "prompt.md").read_text(encoding="utf-8")
    assert machine.STEP_NOTES[0] not in opus
    assert f"- Fallback: step 2 on {CODEX} did not finish the build: FAILED: exit 1\n" in opus


def test_one_trial_2_first_builds_at_cap_minus_1_give_1_trial_item(tmp_path, monkeypatch):
    import threading

    from test_wb_machine import Opened
    from wb import intake
    from wb_fakes import make_work_tree

    cfg, personas, _, _ = low_item(tmp_path, monkeypatch, "a")
    for key in ("small_runner", "small_runner_items"):  # only the Codex trial asks for the lock
        del personas["roles"]["builder"][key]
    personas["roles"]["builder"]["low_runner_items"] = 2
    make_work_tree(cfg, "b")
    assert intake.intake(cfg, str(tmp_path / "spec.md"), "b") == []
    put(cfg, "c1", runner=CODEX)  # 1 place is left
    for item_id in ("a", "b"):
        st = state.load(cfg, item_id)
        st["stage"] = "build"
        state.save(cfg, st)
    checked, both, real = [], threading.Event(), machine.low_trial

    def low_trial(cfg, personas, item_id):  # the hook between the trial check and the save of the open step
        n = real(cfg, personas, item_id)
        checked.append(n)
        if len(checked) >= 2:
            both.set()
        both.wait(1)  # with no lock the other item checks now; with the lock it waits for this save
        return n

    runners = {}

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        runners[Path(folder).name] = runner
        raise Opened

    monkeypatch.setattr(machine, "low_trial", low_trial)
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
    assert sorted(runners.values()) == [CODEX, "fake-builder"]


# --- AC 3: the stop of each trial counts its own items ---

def fell_back(cfg, item_id, **fields):
    """A Codex trial item whose first build fell back, rebuilt on the role map."""
    st = put(cfg, item_id, runner=CODEX, **fields)
    st["steps"][0]["fallback"] = "FAILED: exit 1"
    st["steps"].append({"n": 2, "stage": "build", "role": "builder", "runner": "fake-builder", "run_folder": "x"})
    state.save(cfg, st)


def test_stop_4_rework_rounds_over_the_codex_items_stop_the_codex_trial_only(tmp_path):
    cfg, personas = low_setup(tmp_path)
    put(cfg, "c1", runner=CODEX, rounds=2, limit=9)
    fell_back(cfg, "c2", rounds=1, limit=9)  # the rounds of a fallback item count
    put(cfg, "s1", runner="fake-small", rounds=3, limit=9)  # a Sonnet item: not in the Codex count
    assert (machine.low_trial(cfg, personas, "7"), machine.trial(cfg, personas, "7")) == ("open", "open")
    fell_back(cfg, "c2", rounds=2, limit=9)
    assert (machine.low_trial(cfg, personas, "7"), machine.trial(cfg, personas, "7")) == ("stopped", "open")


def test_stop_1_codex_item_that_used_all_its_rounds_stops_the_codex_trial_only(tmp_path):
    cfg, personas = low_setup(tmp_path)
    fell_back(cfg, "c1", rounds=1, limit=2)
    assert machine.low_trial(cfg, personas, "7") == "open"
    fell_back(cfg, "c1", rounds=2, limit=2)
    assert (machine.low_trial(cfg, personas, "7"), machine.trial(cfg, personas, "7")) == ("stopped", "open")


@pytest.mark.parametrize("rounds,limit", [(4, 9), (2, 2)])
def test_stop_the_reverse_a_stop_of_the_sonnet_trial_leaves_the_codex_trial_open(tmp_path, rounds, limit):
    cfg, personas = low_setup(tmp_path)
    put(cfg, "s1", runner="fake-small", rounds=rounds, limit=limit)
    put(cfg, "c1", runner=CODEX, rounds=1, limit=9)
    assert (machine.low_trial(cfg, personas, "7"), machine.trial(cfg, personas, "7")) == ("open", "stopped")
    assert choice(cfg, personas) == CODEX


# --- AC 4: the record in wb status ---

def test_record_wb_status_shows_built_by_codex(tmp_path, monkeypatch, capsys):
    from wb.cli import main

    cfg, personas, r, codex = low_item(tmp_path, monkeypatch)
    codex.add()
    happy(r)
    machine.run_next(cfg, personas, "7")
    assert main(["status", "7"], cfg=cfg, personas=personas) == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"  built by: {CODEX}" in lines and not any(x.startswith("  fallback:") for x in lines)


def test_record_wb_status_shows_the_fallback_and_built_by_the_role_map(tmp_path, monkeypatch, capsys):
    from wb.cli import main

    cfg, personas, r, codex = low_item(tmp_path, monkeypatch)
    codex.add(status="FAILED", reason="exit 1")
    happy(r)
    machine.run_next(cfg, personas, "7")
    assert main(["status", "7"], cfg=cfg, personas=personas) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "  built by: fake-builder" in lines and f"  built by: {CODEX}" not in lines
    assert f"  fallback: step 2 on {CODEX}: FAILED: exit 1" in lines


# --- rework round 2: a real Codex quota failure stops the trial ---

def test_quota_a_real_codex_quota_failure_writes_the_stop_file_and_stops_the_trial(tmp_path, monkeypatch):
    """No stop file by hand: the real step runs a fake codex CLI whose stream ends in a turn.failed quota event."""
    import runner_fakes
    from runner import step as runner_step

    cfg, personas, r = start(tmp_path, monkeypatch, "7",
                             spec_text=GOOD_SPEC_TEXT.replace("**Tier:** Medium", "**Tier:** Low"))
    cfg["runners"][CODEX] = {"adapter": "codex", "model": "m", "sandbox": "read-only", "guard": False}
    personas["roles"]["builder"].update(low_runner=CODEX, low_runner_items=10)
    fakes = machine.run_step  # the fake roles of Replies, on the real step

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        return (runner_step.run_step if runner == CODEX else fakes)(folder, prompt, timeout, runner, out, cfg=cfg)

    monkeypatch.setattr(machine, "run_step", step)
    runner_fakes.install(monkeypatch, tmp_path, "codex")
    runner_fakes.output(monkeypatch, tmp_path, json.dumps(
        {"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again later."}}) + "\n")
    monkeypatch.setenv("FAKE_CLI_EXIT", "1")
    assert machine.codex_admits(cfg)
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert builders(st)[0] == (CODEX, "FAILED: quota stop: You've hit your usage limit. Try again later.")
    assert machine.quota_until(cfg, CODEX) is not None
    assert not machine.codex_admits(cfg)
    assert choice(cfg, personas, "8") != CODEX
