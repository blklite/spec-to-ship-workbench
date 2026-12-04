"""the builder choice. option_runner builds the first build of a Low or Medium item while it has no
quota stop and a free place; a failed or not READY build there falls back at once to the role map."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from test_wb_machine import GO, READY, happy, put
from wb import events, machine, state, status
from conftest import ROOT
from wb_fakes import GOOD_SPEC_TEXT, HEAD, make_cfg, start
from wb_fakes import reply as wb_reply

NEON = "neon-build"


def option_setup(tmp_path, small=True):
    """A config whose builder has the option runner neon-build and, with small, the open trial fake-small."""
    cfg, personas = make_cfg(tmp_path)
    cfg["runners"][NEON] = dict(cfg["runners"]["fake-builder"])
    personas["roles"]["builder"]["option_runner"] = NEON
    if small:
        cfg["runners"]["fake-small"] = dict(cfg["runners"]["fake-builder"])
        personas["roles"]["builder"].update(small_runner="fake-small", small_runner_items=10)
    state.home(cfg).mkdir(parents=True, exist_ok=True)
    return cfg, personas


def stop_quota(cfg, minutes=60):
    until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=minutes)
    machine.quota_file(cfg, NEON).write_text(json.dumps({"until": until.isoformat()}), encoding="utf-8")


def fill(cfg, k):
    for i in range(k):
        put(cfg, f"open{i}", runner=NEON, running=True, size="Medium")


# --- AC 1: the order ---

@pytest.mark.parametrize("tier", ["Low", "Medium"])
@pytest.mark.parametrize("size", ["Small", "Medium"])
def test_order_a_first_low_or_medium_build_goes_to_the_option_runner(tmp_path, tier, size):
    cfg, personas = option_setup(tmp_path)
    assert machine.builder_runner(cfg, personas, put(cfg, "7", runner=None, size=size, tier=tier), "builder") == NEON


def test_order_high_stays_on_the_role_map(tmp_path):
    cfg, personas = option_setup(tmp_path)
    for size in ("Small", "Medium"):
        st = put(cfg, "7", runner=None, size=size, tier="High")
        assert machine.builder_runner(cfg, personas, st, "builder") == "fake-builder"


def test_order_a_tier_outside_option_tiers_takes_the_next_choice(tmp_path):
    cfg, personas = option_setup(tmp_path)
    personas["roles"]["builder"]["option_tiers"] = ["Low"]
    assert machine.builder_runner(cfg, personas, put(cfg, "7", runner=None, tier="Medium"), "builder") == "fake-small"
    assert machine.builder_runner(cfg, personas, put(cfg, "8", runner=None, tier="Low"), "builder") == NEON


@pytest.mark.parametrize("stop", ["quota", "cap"])
def test_order_under_a_quota_stop_or_the_cap_small_takes_the_trial_else_the_role_map(tmp_path, stop):
    cfg, personas = option_setup(tmp_path)
    stop_quota(cfg) if stop == "quota" else fill(cfg, machine.OPTION_CAP)
    assert machine.builder_runner(cfg, personas, put(cfg, "7", runner=None), "builder") == "fake-small"
    st = put(cfg, "8", runner=None, size="Medium")
    assert machine.builder_runner(cfg, personas, st, "builder") == "fake-builder"
    personas["roles"]["builder"]["small_runner_items"] = 1
    put(cfg, "t1")  # the trial is full
    assert machine.builder_runner(cfg, personas, put(cfg, "7", runner=None), "builder") == "fake-builder"


def test_order_only_the_first_build_and_only_the_builder(tmp_path):
    cfg, personas = option_setup(tmp_path)
    for runner in (NEON, "fake-builder"):  # a later build of a Neon item: the role map
        assert machine.builder_runner(cfg, personas, put(cfg, "7", runner=runner), "builder") == "fake-builder"
    assert machine.builder_runner(cfg, personas, put(cfg, "8"), "builder") == "fake-small"  # a trial item stays
    st = put(cfg, "9", runner=None)
    for role in ("rework", "reviewer", "second-reviewer", "spec-checker"):
        assert machine.builder_runner(cfg, personas, st, role) == f"fake-{role}"


def test_order_with_no_option_runner_as_before(tmp_path):
    cfg, personas = option_setup(tmp_path)
    del personas["roles"]["builder"]["option_runner"]
    assert machine.builder_runner(cfg, personas, put(cfg, "7", runner=None), "builder") == "fake-small"
    st = put(cfg, "8", runner=None, size="Medium")
    assert machine.builder_runner(cfg, personas, st, "builder") == "fake-builder"


# --- AC 2 and AC 3: the fallback and the READY rule, through run-next ---

SELF = "SELF-CHECK: 9 of 10 mutants killed, 1 survived, by builder"
CR = "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"
GOOD = f"Built.\n\n{SELF}\n{CR}\n\nBUILD: READY {HEAD}"
CALL = {"exit": 0, "status": None, "quota": False, "code_review": CR}


class Neon:
    """The fake steps of neon-build: each takes the next (status, reply, nested lines, counters) of the queue, writes
    reply.txt and nested.jsonl to its run folder and gives counters as run_step does; other runners run as before."""

    def __init__(self, monkeypatch):
        self.queue, self.prompts = [], []
        inner = machine.run_step

        def step(folder, prompt, timeout, runner, out, *, cfg=None):
            if runner != NEON:
                return inner(folder, prompt, timeout, runner, out, cfg=cfg)
            self.prompts.append(Path(prompt).read_bytes())
            status, text, nested, extra = self.queue.pop(0)
            text = text.replace(HEAD, machine.head(folder) or "")
            (Path(out) / "reply.txt").write_text(text, encoding="utf-8")
            if nested is not None:
                (Path(out) / "nested.jsonl").write_text("".join(json.dumps(x) + "\n" for x in nested),
                                                        encoding="utf-8")
            return {"status": status, "last_line": text.splitlines()[-1] if status == "OK" else None,
                    "reason": "ok", "usd": 0.5, "seconds": 1.0, "end": "2026-11-22T10:00:00Z",
                    "quota_resets_at": None, "run_folder": str(out), **extra}

        monkeypatch.setattr(machine, "run_step", step)

    def add(self, status="OK", text=GOOD, nested=(CALL,), **extra) -> "Neon":
        self.queue.append((status, text, None if nested is None else list(nested), extra))
        return self


def neon_item(tmp_path, monkeypatch, tier="Medium"):
    """An item after intake whose builder has the option runner neon-build: (cfg, personas, replies, neon)."""
    cfg, personas, r = start(tmp_path, monkeypatch,
                             spec_text=GOOD_SPEC_TEXT.replace("**Tier:** Medium", f"**Tier:** {tier}"))
    cfg["runners"][NEON] = dict(cfg["runners"]["fake-builder"])
    personas["roles"]["builder"]["option_runner"] = NEON
    return cfg, personas, r, Neon(monkeypatch)


def events_of(cfg, kind):
    path = state.home(cfg) / events.FILE
    return [e for e in map(json.loads, path.read_text(encoding="utf-8").splitlines()) if e["kind"] == kind]


def builders(st):
    return [(s["runner"], s.get("fallback")) for s in st["steps"] if s["role"] == "builder"]


FALLS = {
    "failed": (dict(status="FAILED", reason="exit 1"), "FAILED: exit 1"),
    "timeout": (dict(status="TIMEOUT", reason="the time limit"), "TIMEOUT: the time limit"),
    "quota": (dict(status="FAILED", reason="quota stop: Resets in 2h"), "FAILED: quota stop: Resets in 2h"),
    "unavailable": (dict(status="UNAVAILABLE", reason="no CLI"), "UNAVAILABLE: no CLI"),
    "blocked": (dict(text="A question.\nA) yes\nB) no\nBUILD: BLOCKED - a question"), "BLOCKED"),
    "no line": (dict(text="Built.\n\nBUILD: DONE"), "not READY: the last line does not fit item 7"),
    "not ready": (dict(text=f"Built.\n\nBUILD: READY {HEAD}"), "not READY: no SELF-CHECK line with k + s = n"),
}


@pytest.mark.parametrize("case", list(FALLS))
def test_fallback_a_neon_build_that_fails_is_followed_at_once_by_1_role_map_build(tmp_path, monkeypatch, case):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    args, why = FALLS[case]
    neon.add(**args)
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    assert builders(st) == [(NEON, why), ("fake-builder", None)]
    assert [e["reason"] for e in events_of(cfg, "builder_fallback")] == [why]
    assert events_of(cfg, "builder_fallback")[0]["step"] == 2


def test_fallback_keeps_the_retry_of_the_item(tmp_path, monkeypatch):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    neon.add(status="FAILED", reason="exit 1")
    happy(r.add("builder", wb_reply("Broken.", exit_code=1), READY))
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"]) == ("delivery", "ready")  # the Opus failure took the 1 retry
    assert [x[0] for x in builders(st)] == [NEON, "fake-builder", "fake-builder"]
    assert [s["status"] for s in st["steps"] if s["role"] == "builder"] == ["FAILED", "FAILED", "OK"]


def test_fallback_an_opus_failure_keeps_the_old_rule(tmp_path, monkeypatch):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch, tier="High")
    st = state.load(cfg, "7")
    st["approvals"].append({"kind": "high", "head": "x", "time": "2026-11-22T10:00:00Z"})
    state.save(cfg, st)
    happy(r.add("builder", wb_reply("Broken.", exit_code=1), wb_reply("Broken.", exit_code=1)))
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"], st["question"]["case"]) == ("build", "waiting", 2)
    assert builders(st) == [("fake-builder", None), ("fake-builder", None)] and neon.queue == []
    assert events_of(cfg, "builder_fallback") == []


def test_fallback_a_neon_blocked_build_does_not_wait(tmp_path, monkeypatch):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    neon.add(text="Notes.\n\nBUILD: BLOCKED - the owner must choose")
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert st["question"] is None and st["status"] == "ready"
    assert builders(st) == [(NEON, "BLOCKED"), ("fake-builder", None)]


def test_fallback_an_interrupted_neon_build_falls_back(tmp_path, monkeypatch):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    st = state.load(cfg, "7")
    st.update(stage="build", open_step={"n": 2, "stage": "build", "role": "builder", "runner": NEON,
                                        "run_folder": str(tmp_path / "x"), "head_before": None, "start": "x"})
    st["steps"].append({"n": 1, "stage": "spec-check", "role": "spec-checker", "runner": "fake-spec-checker",
                        "run_folder": "x", "status": "OK", "last_line": GO, "reason": "", "usd": 0.0,
                        "seconds": 0.0, "tokens": {}, "head_before": None, "head_after": None,
                        "outcome": {"verdict": "GO"}})
    state.save(cfg, st)
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert builders(st) == [(NEON, "FAILED: interrupted"), ("fake-builder", None)]
    assert st["status"] == "ready" and st["retried"] is False


def test_fallback_the_next_prompt_names_the_step_and_reason(tmp_path, monkeypatch):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    neon.add(status="TIMEOUT", reason="the time limit")
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    prompt = (Path(st["steps"][2]["run_folder"]) / "prompt.md").read_text(encoding="utf-8")
    assert f"- Fallback: step 2 on {NEON} did not finish the build: TIMEOUT: the time limit\n" in prompt
    assert "Fallback" not in neon.prompts[0].decode("utf-8")


@pytest.mark.parametrize("case", ["no self-check", "k + s not n", "568", "head", "good", "no mutants"])
def test_ready_rule_only_a_good_reply_goes_to_review(tmp_path, monkeypatch, case):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    failed = {**CALL, "exit": 1}  # 568: the reply quotes a nested review that failed
    text, nested, why = {
        "no self-check": (GOOD.replace(SELF, "Self-check done."), [CALL], "no SELF-CHECK line with k + s = n"),
        "k + s not n": (GOOD.replace("1 survived", "2 survived"), [CALL], "no SELF-CHECK line with k + s = n"),
        "568": (GOOD, [failed], f"no nested call with exit 0 gave {CR}"),
        "head": (GOOD.replace(HEAD, "0" * 40), [CALL], None),
        "good": (GOOD, [CALL], None),
        "no mutants": (GOOD.replace(SELF, "SELF-CHECK: no mutants, by builder: docs only"), [CALL], None),
    }[case]
    neon.add(text=text, nested=nested)
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    neon_step = st["steps"][1]
    if case in ("good", "no mutants"):
        assert builders(st) == [(NEON, None)]
        assert [s["stage"] for s in st["steps"]][2] == "review" and st["status"] == "ready"
    else:
        assert neon_step.get("fallback", "").startswith("not READY: ")
        assert why is None or neon_step["fallback"] == f"not READY: {why}"
        assert [x[0] for x in builders(st)] == [NEON, "fake-builder"]
        assert st["steps"][2]["role"] == "builder"  # not the review


def test_ready_rule_with_no_nested_log_a_code_review_line_fails(tmp_path, monkeypatch):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    neon.add(nested=None)
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert st["steps"][1]["fallback"] == f"not READY: no nested call with exit 0 gave {CR}"


def test_ready_rule_with_no_nested_log_and_no_code_review_line_is_ready(tmp_path, monkeypatch):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    neon.add(text=GOOD.replace(f"{CR}\n", ""), nested=None)
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert builders(st) == [(NEON, None)] and st["status"] == "ready"


@pytest.mark.parametrize("case", ["no self-check", "k + s not n", "568"])
def test_ready_rule_not_on_opus(tmp_path, monkeypatch, case):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    del personas["roles"]["builder"]["option_runner"]
    text = {"no self-check": READY, "k + s not n": READY.replace("Built.", SELF.replace("1 survived", "5 survived")),
            "568": READY.replace("Built.", f"{SELF}\n{CR}")}[case]
    happy(r.add("builder", text))
    st = machine.run_next(cfg, personas, "7")
    assert builders(st) == [("fake-builder", None)] and st["status"] == "ready"


# --- AC 4: the quota stop and the load cap ---

T0 = dt.datetime(2026, 11, 22, 10, 0, tzinfo=dt.timezone.utc)


def clock(monkeypatch, t):
    monkeypatch.setattr(machine, "utc_now", lambda: t)


@pytest.mark.parametrize("resets, until", [(None, "2026-11-22T12:00:00Z"),
                                           ("2026-11-22T13:30:00Z", "2026-11-22T13:30:00Z")])
def test_quota_a_quota_stop_writes_the_file(tmp_path, monkeypatch, resets, until):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    neon.add(status="FAILED", reason="quota stop: Resets in 3h30m", end="2026-11-22T10:00:00Z", quota_resets_at=resets)
    happy(r)
    machine.run_next(cfg, personas, "7")  # the step starts now, not at its end
    assert json.loads(machine.quota_file(cfg, NEON).read_text(encoding="utf-8")) == {"until": until}


def test_quota_no_file_with_no_quota_stop(tmp_path, monkeypatch):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    neon.add(status="FAILED", reason="exit 1")
    happy(r)
    machine.run_next(cfg, personas, "7")
    assert not machine.quota_file(cfg, NEON).exists()


def test_quota_first_builds_skip_the_runner_until_its_time(tmp_path, monkeypatch):
    cfg, personas = option_setup(tmp_path, small=False)
    machine.quota_file(cfg, NEON).write_text(json.dumps({"until": "2026-11-22T12:00:00Z"}), encoding="utf-8")
    st = put(cfg, "7", runner=None)
    for t, runner in ((T0, "fake-builder"), (T0.replace(hour=11, minute=59, second=59), "fake-builder"),
                      (T0.replace(hour=12), NEON), (T0.replace(hour=13), NEON)):
        clock(monkeypatch, t)
        assert machine.builder_runner(cfg, personas, st, "builder") == runner, t


def test_quota_a_bad_file_is_no_stop(tmp_path):
    cfg, personas = option_setup(tmp_path, small=False)
    machine.quota_file(cfg, NEON).write_text("{", encoding="utf-8")
    assert machine.builder_runner(cfg, personas, put(cfg, "7", runner=None), "builder") == NEON


def test_quota_of_another_runner_is_no_stop(tmp_path):
    cfg, personas = option_setup(tmp_path, small=False)
    machine.quota_file(cfg, "neon").write_text(json.dumps({"until": "2999-01-01T00:00:00Z"}), encoding="utf-8")
    assert machine.builder_runner(cfg, personas, put(cfg, "7", runner=None), "builder") == NEON


def test_load_3_open_neon_builds_send_a_4th_to_the_next_choice(tmp_path):
    cfg, personas = option_setup(tmp_path, small=False)
    st = put(cfg, "7", runner=None)
    put(cfg, "done", runner=NEON)  # a finished build is no load
    put(cfg, "opus", runner="fake-builder", running=True)  # an open build on another runner is no load
    fill(cfg, 2)
    assert machine.builder_runner(cfg, personas, st, "builder") == NEON
    fill(cfg, 3)
    assert machine.builder_runner(cfg, personas, st, "builder") == "fake-builder"


def test_load_2_first_builds_with_1_place_left_give_1_neon_build(tmp_path, monkeypatch):
    import threading

    from test_wb_machine import Opened
    from wb import intake
    from wb_fakes import make_work_tree

    cfg, personas, _ = start(tmp_path, monkeypatch, "a", spec_text=GOOD_SPEC_TEXT)
    make_work_tree(cfg, "b")
    assert intake.intake(cfg, str(tmp_path / "spec.md"), "b") == []
    cfg["runners"][NEON] = dict(cfg["runners"]["fake-builder"])
    personas["roles"]["builder"]["option_runner"] = NEON
    fill(cfg, machine.OPTION_CAP - 1)  # 1 place is left
    for item_id in ("a", "b"):
        st = state.load(cfg, item_id)
        st["stage"] = "build"
        state.save(cfg, st)
    checked, both, real = [], threading.Event(), machine.open_builds

    def open_builds(cfg, runner):  # the hook between the load check and the save of the open step
        n = real(cfg, runner)
        checked.append(n)
        if len(checked) >= 2:
            both.set()
        both.wait(1)  # with no lock the other item checks now; with the lock it waits for this save
        return n

    runners = {}

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        runners[Path(folder).name] = runner
        raise Opened

    monkeypatch.setattr(machine, "open_builds", open_builds)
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
    assert sorted(runners.values()) == ["fake-builder", NEON]


# --- AC 5: the step notes and the guard ---

def test_notes_a_neon_build_prompt_ends_its_inputs_block_with_the_3_lines(tmp_path, monkeypatch):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    neon.add()
    happy(r)
    machine.run_next(cfg, personas, "7")
    head, rest = neon.prompts[0].decode("utf-8").split("\n\n", 1)[1].split("\n\n", 1)
    assert head.splitlines()[-3:] == list(machine.STEP_NOTES)
    assert rest.encode("utf-8") == (ROOT / "prompts" / "build.md").read_bytes()
    assert len(machine.STEP_NOTES) == 3 and "SELF-CHECK" in machine.STEP_NOTES[2]


def test_notes_in_the_wrapped_form_too(tmp_path):
    from test_wb_prompt import item

    spec = tmp_path / "spec.md"
    spec.write_text("spec", encoding="utf-8")
    st = item()
    st["spec"]["path"] = str(spec)
    (tmp_path / "inputs").mkdir()
    lines = machine.write_prompt(st, "builder", tmp_path, tmp_path / "inputs", notes=True).read_text(
        encoding="utf-8").split("\n\n")[1].splitlines()
    assert lines[0] == "- Item: 7" and lines[1] == f"- Spec: {tmp_path / 'inputs' / 'spec.md'}"
    assert lines[-3:] == list(machine.STEP_NOTES)


@pytest.mark.parametrize("why", ["high", "cap"])
def test_notes_an_opus_prompt_is_byte_for_byte_as_before(tmp_path, monkeypatch, why):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch, tier="High" if why == "high" else "Medium")
    st = state.load(cfg, "7")
    st["approvals"].append({"kind": "high", "head": "x", "time": "2026-11-22T10:00:00Z"})
    state.save(cfg, st)
    if why == "cap":
        fill(cfg, machine.OPTION_CAP)
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    build = next(s for s in st["steps"] if s["role"] == "builder")
    assert build["runner"] == "fake-builder"
    spec_reply = machine.reply_path(st["steps"][0])
    golden = (f"# Inputs\n\n- Item: 7\n- Spec: {st['spec']['path']}\n- Work folder: {st['work']['folder']}\n"
              f"- Branch: {st['work']['branch']}\n- Base: {st['work']['base']}\n"
              f"- Reply of step 1 (spec-checker): {spec_reply}\n"
              f"- Test wrapper: python3 {ROOT / 'scripts' / 'wb-test.py'} --log-dir {build['run_folder']}/test-logs"
              " [pytest args]\n\n").encode("utf-8")
    assert (Path(build["run_folder"]) / "prompt.md").read_bytes() == golden + (
        ROOT / "prompts" / "build.md").read_bytes()


GOOGLE = "AI" + "za" + "Zq" * 17 + "Z"  # the shape of a Google API key: class google-key


def test_guard_a_google_key_in_a_commit_stops_a_neon_step_before_it_starts(tmp_path, monkeypatch):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    cfg["runners"][NEON]["guard"] = True  # as the antigravity adapter is by default; the role runner has none
    work = Path(cfg["work"]["home"]) / "7"
    (work / "notes.txt").write_text("line one\nkey = " + GOOGLE + "\n", encoding="utf-8")
    from wb_fakes import git
    git(work, "add", "notes.txt")
    git(work, "commit", "-q", "-m", "notes")
    neon.add()
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"], st["question"]["case"]) == ("build", "waiting", 2)
    assert st["question"]["text"].startswith("Before the builder step, the secret guard found 2 hits:")
    assert "google-key" in st["question"]["text"] and GOOGLE not in st["question"]["text"]
    assert neon.prompts == [] and [s["role"] for s in st["steps"]] == ["spec-checker"]


# --- AC 6: the record in wb status ---

def test_status_built_by(tmp_path, monkeypatch, capsys):
    from wb.cli import main

    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    neon.add(status="FAILED", reason="exit 1")
    happy(r)
    machine.run_next(cfg, personas, "7")
    assert main(["status", "7"], cfg=cfg, personas=personas) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "  built by: fake-builder" in lines and not any(x.startswith("  built by: neon") for x in lines)
    assert f"  fallback: step 2 on {NEON}: FAILED: exit 1" in lines


def test_status_built_by_neon_and_no_fallback_line(tmp_path, monkeypatch, capsys):
    from wb.cli import main

    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    neon.add()
    happy(r)
    machine.run_next(cfg, personas, "7")
    assert main(["status", "7"], cfg=cfg, personas=personas) == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"  built by: {NEON}" in lines and not any(x.startswith("  fallback:") for x in lines)


def test_status_shows_the_quota_stop_while_it_lasts(tmp_path, monkeypatch, capsys):
    from wb.cli import main

    cfg, personas = option_setup(tmp_path, small=False)
    put(cfg, "7", runner=None)
    cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
    machine.quota_file(cfg, NEON).write_text(json.dumps({"until": "2026-11-22T12:00:00Z"}), encoding="utf-8")
    clock(monkeypatch, T0)
    assert main(["status"], cfg=cfg, personas=personas) == 0
    assert capsys.readouterr().out.splitlines()[1] == f"quota stop: {NEON} until 2026-11-22 06:00 CST"
    clock(monkeypatch, T0.replace(hour=12))
    assert main(["status"], cfg=cfg, personas=personas) == 0
    assert not any(x.startswith("quota stop") for x in capsys.readouterr().out.splitlines())


# --- the self-review: no endless fallback, no crash on what the step wrote, the shim's failed call ---

def test_fallback_only_from_the_first_build_when_the_role_map_names_the_same_runner(tmp_path, monkeypatch):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    personas["roles"]["builder"]["runner"] = NEON
    neon.add(status="UNAVAILABLE", reason="no CLI").add(status="UNAVAILABLE", reason="no CLI").add(
        status="UNAVAILABLE", reason="no CLI")
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"], st["question"]["case"]) == ("build", "waiting", 2)
    assert builders(st) == [(NEON, "UNAVAILABLE: no CLI"), (NEON, None), (NEON, None)]


@pytest.mark.parametrize("case", ["bad bytes", "long digits", "status error"])
def test_ready_rule_what_the_step_wrote_never_crashes_and_a_failed_call_backs_nothing(tmp_path, monkeypatch, case):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    text = GOOD.replace(SELF, f"SELF-CHECK: {'9' * 5000} of 1 mutants killed, 0 survived, by builder") \
        if case == "long digits" else GOOD
    neon.add(text=text, nested=[{**CALL, "status": "ERROR"}] if case == "status error" else [CALL])
    if case == "bad bytes":  # the step can write any byte to its nested log
        def bad_nested(folder, prompt, timeout, runner, out, *, cfg=None, inner=machine.run_step):
            c = inner(folder, prompt, timeout, runner, out, cfg=cfg)
            if runner == NEON:
                (Path(out) / "nested.jsonl").write_bytes(b"\xff\xfe" + json.dumps(CALL).encode() + b"\n")
            return c

        monkeypatch.setattr(machine, "run_step", bad_nested)
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    why = {"bad bytes": f"no nested call with exit 0 gave {CR}", "long digits": "no SELF-CHECK line with k + s = n",
           "status error": f"no nested call with exit 0 gave {CR}"}[case]
    assert builders(st) == [(NEON, f"not READY: {why}"), ("fake-builder", None)] and st["status"] == "ready"


def test_quota_the_file_is_replaced_whole(tmp_path):
    cfg, _ = option_setup(tmp_path, small=False)
    machine.stop_quota(cfg, NEON, {"quota_resets_at": "2026-11-22T13:00:00Z"})
    machine.stop_quota(cfg, NEON, {"quota_resets_at": None, "end": "2026-11-22T10:00:00Z"})
    assert json.loads(machine.quota_file(cfg, NEON).read_text(encoding="utf-8")) == {"until": "2026-11-22T12:00:00Z"}
    assert sorted(p.name for p in state.home(cfg).iterdir()) == [f"quota-{NEON}.json"]


def test_status_built_by_is_the_last_ready_build_that_did_not_fall_back(tmp_path, monkeypatch, capsys):
    from wb.cli import main

    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    neon.add(text=GOOD.replace(SELF, "Self-check done."))  # READY, but not by the rule: a fallback
    happy(r)
    machine.run_next(cfg, personas, "7")
    assert main(["status", "7"], cfg=cfg, personas=personas) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [x for x in lines if x.startswith(("  built by:", "  fallback:"))] == [
        "  built by: fake-builder", f"  fallback: step 2 on {NEON}: not READY: no SELF-CHECK line with k + s = n"]
    ready = {"role": "builder", "outcome": {"verdict": "READY"}}
    assert status.built_by([{**ready, "runner": NEON}, {**ready, "runner": "fake-builder"}]) == "fake-builder"
    assert status.built_by([{**ready, "runner": NEON, "fallback": "not READY: x"}]) is None  # the next build is due


# --- rework round 1: the READY check is saved with the build; the quota file has 1 temporary file per write ---

class Died(BaseException):
    """A run that dies (a reboot): no except clause of run-next catches it."""


def test_fallback_a_run_that_dies_right_after_the_save_of_the_build_does_not_push_it(tmp_path, monkeypatch):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    neon.add(text=GOOD.replace(SELF, "Self-check done."))  # READY, but not by the rule
    happy(r)
    save, dead = state.save, []

    def dying_save(cfg_, st):  # the run dies right after the first save that holds the finished Neon build
        save(cfg_, st)
        if not dead and any(s["role"] == "builder" and s["runner"] == NEON for s in st["steps"]):
            dead.append(json.loads(json.dumps(st)))
            raise Died

    monkeypatch.setattr(state, "save", dying_save)
    with pytest.raises(Died):
        machine.run_next(cfg, personas, "7")
    assert dead[0]["steps"][-1]["fallback"] == "not READY: no SELF-CHECK line with k + s = n"
    pushed = []
    deliver = machine.deliver
    monkeypatch.setattr(machine, "deliver", lambda cfg_, st, sha: pushed.append(st["steps"][-1]["runner"])
                        or deliver(cfg_, st, sha))
    st = machine.run_next(cfg, personas, "7")  # the next run-next
    assert pushed == ["fake-builder"]  # never the build that is not READY
    assert builders(st) == [(NEON, "not READY: no SELF-CHECK line with k + s = n"), ("fake-builder", None)]
    assert st["status"] == "ready"


def test_quota_2_stops_at_the_same_time_leave_valid_json_with_1_of_the_2_values(tmp_path):
    import sys
    import threading

    cfg, _ = option_setup(tmp_path, small=False)
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # many thread switches inside each write
    values = ["2026-11-22T12:00:00Z", "2026-11-22T13:00:00Z"]
    machine.stop_quota(cfg, NEON, {"quota_resets_at": values[0]})
    seen, done = [], threading.Event()

    def writer(until):
        for _ in range(300):
            machine.stop_quota(cfg, NEON, {"quota_resets_at": until})

    def reader():
        while not done.is_set():
            text = machine.quota_file(cfg, NEON).read_text(encoding="utf-8")
            try:
                seen.append(json.loads(text)["until"])
            except ValueError:
                seen.append(f"broken: {text!r}")

    threads = [threading.Thread(target=writer, args=(v,)) for v in values]
    watch = threading.Thread(target=reader)
    try:
        watch.start()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        done.set()
        watch.join()
        sys.setswitchinterval(interval)
    assert seen and set(seen) <= set(values), sorted(set(seen) - set(values))[:3]
    assert json.loads(machine.quota_file(cfg, NEON).read_text(encoding="utf-8"))["until"] in values
    assert sorted(p.name for p in state.home(cfg).iterdir()) == [f"quota-{NEON}.json"]  # no temporary file left


# --- rework round 2: a recorded fallback wins over trial membership ---

def test_fallback_wins_over_the_trial_when_option_runner_and_small_runner_are_the_same(tmp_path):
    cfg, personas = option_setup(tmp_path, small=False)
    personas["roles"]["builder"].update(small_runner=NEON, small_runner_items=10)
    st = put(cfg, "7", runner=None)
    assert machine.builder_runner(cfg, personas, st, "builder") == NEON  # the first build
    st["steps"].append({"n": 1, "stage": "build", "role": "builder", "runner": NEON, "run_folder": "x",
                        "fallback": "FAILED: exit 1"})
    assert machine.builder_runner(cfg, personas, st, "builder") == "fake-builder"
    st["steps"][-1].pop("fallback")  # no fallback: a trial item stays on small_runner, as before
    assert machine.builder_runner(cfg, personas, st, "builder") == NEON


def test_fallback_a_failed_build_goes_to_the_role_map_when_small_runner_names_the_option_runner(tmp_path, monkeypatch):
    cfg, personas, r, neon = neon_item(tmp_path, monkeypatch)
    personas["roles"]["builder"].update(small_runner=NEON, small_runner_items=10)
    neon.add(status="FAILED", reason="exit 1")
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    assert builders(st) == [(NEON, "FAILED: exit 1"), ("fake-builder", None)] and neon.queue == []


# --- rework round 3: the trial branch keeps the limits of the optional runner ---

@pytest.mark.parametrize("stop", ["quota", "cap"])
def test_order_a_trial_on_the_option_runner_keeps_its_quota_stop_and_cap(tmp_path, stop):
    cfg, personas = option_setup(tmp_path, small=False)
    personas["roles"]["builder"].update(small_runner=NEON, small_runner_items=10)
    assert machine.builder_runner(cfg, personas, put(cfg, "7", runner=None), "builder") == NEON  # no limit: Neon
    stop_quota(cfg) if stop == "quota" else fill(cfg, machine.OPTION_CAP)
    st = put(cfg, "7", runner=None)  # a Small Low or Medium first build, the trial open
    assert machine.trial(cfg, personas, "7") == "open"
    assert machine.builder_runner(cfg, personas, st, "builder") == "fake-builder"
