"""wb status on a fixture state, and the subagent cost
field of the tracker after each step."""

from __future__ import annotations

import json

import pytest

from wb import machine, state, tracker
from wb.cli import main
from wb_fakes import ONE_DOLLAR, make_cfg, reply, start


def step(n, stage, role, usd, tokens, seconds, status="OK", last="X: OK"):
    return {"n": n, "stage": stage, "role": role, "runner": f"fake-{role}", "run_folder": f"/runs/{n}",
            "status": status, "last_line": last if status == "OK" else None, "reason": "why",
            "usd": usd, "seconds": seconds, "tokens": dict(zip(("input", "cache_read", "cache_write", "output"),
                                                                tokens)),
            "head_before": None, "head_after": None, "outcome": None}


@pytest.fixture
def fixture_state(tmp_path):
    cfg, personas = make_cfg(tmp_path)
    st = state.new("7")
    st.update(tier="Medium", size="Small", limits={"usd": 40.0, "hours": 2.0, "rounds": 2}, stage="rework",
              status="waiting", rounds_used=2, usd=3.5, seconds=1800.0,
              question={"case": 4, "text": "The review has 1 blocking\nfindings.", "run_folder": "/runs/5"},
              not_verified=["step 4: the second review did not run: no CLI"],
              approvals=[{"kind": "merge", "head": "a" * 40, "time": "T1", "void": "T2"}])
    st["steps"] = [step(1, "spec-check", "spec-checker", 0.5, (10, 20, 30, 40), 10.0),
                   step(2, "build", "builder", 2.0, (100, 200, 300, 400), 100.0),
                   step(3, "build", "builder", "unpriced", (1, None, None, 1), 5.0, status="INVALID"),
                   step(4, "review", "second-reviewer", None, (None, None, None, None), 0.0, status="UNAVAILABLE"),
                   step(5, "review", "reviewer", 1.0, (1, 2, 3, 4), 20.0)]
    state.save(cfg, st)
    other = state.new("8")
    other.update(limits={"usd": 100.0, "hours": 4.0, "rounds": 2}, status="ready", stage="delivery")
    state.save(cfg, other)
    return cfg, personas


def out(capsys):
    return capsys.readouterr().out.splitlines()


def test_1_line_for_each_item(fixture_state, capsys):
    cfg, personas = fixture_state
    assert main(["status"], cfg=cfg, personas=personas) == 0
    lines = out(capsys)
    assert lines[:3] == [
        "7 stage=rework status=waiting state=waiting rounds=2/2 usd=3.5/40.0 hours=0.5/2.0",
        "8 stage=delivery status=ready state=gate-pending rounds=0/2 usd=0.0/100.0 hours=0.0/4.0",
        "usage:",
    ]
    assert all(x.startswith("  ") for x in lines[3:])  # the block of wb/usage.py, tests/test_wb_usage.py


def test_the_detail_of_1_item(fixture_state, capsys):
    cfg, personas = fixture_state
    assert main(["status", "7"], cfg=cfg, personas=personas) == 0
    lines = out(capsys)
    assert lines[0] == "7 stage=rework status=waiting state=waiting rounds=2/2 usd=3.5/40.0 hours=0.5/2.0"
    assert lines[1] == "  step 1: spec-check spec-checker on fake-spec-checker: OK usd=0.5 seconds=10.0" \
                       " last line: X: OK (run folder: /runs/1)"
    assert lines[3].startswith("  step 3: build builder on fake-builder: INVALID usd=unpriced ")
    assert lines[3].endswith(" last line: why (run folder: /runs/3)")
    assert lines[6] == "  question: case 4: The review has 1 blocking findings. (run folder: /runs/5)"
    assert lines[7] == "  not verified: step 4: the second review did not run: no CLI"
    assert lines[8] == f"  approval: merge at {'a' * 40} on T1 (void)"


def test_the_approval_line_of_a_spec_bound_high_approval(fixture_state, capsys):
    """a high approval of the spec, kept or not, and void."""
    cfg, personas = fixture_state
    st = state.load(cfg, "7")
    spec = {"kind": "high", "spec_sha256": "0123456789abcdef" * 4, "spec_bytes": 7215, "time": "T3"}
    st["approvals"] = [spec, {**spec, "kept": ["T4", "T5"]}, {**spec, "void": "T6"}]
    state.save(cfg, st)
    assert main(["status", "7"], cfg=cfg, personas=personas) == 0
    assert out(capsys)[8:11] == ["  approval: high of spec 0123456789ab (7215 bytes) on T3",
                                 "  approval: high of spec 0123456789ab (7215 bytes) on T3, kept 2 times",
                                 "  approval: high of spec 0123456789ab (7215 bytes) on T3 (void)"]


def test_json_by_stage_and_by_role(fixture_state, capsys):
    cfg, personas = fixture_state
    assert main(["status", "7", "--json"], cfg=cfg, personas=personas) == 0
    data = json.loads(capsys.readouterr().out)
    assert (data["id"], data["status"], data["item_seconds"]) == ("7", "waiting", 1800.0)
    assert data["by_stage"]["build"] == {"usd": 2.0, "unpriced_steps": 1, "input": 101, "cache_read": 200,
                                         "cache_write": 300, "output": 401, "seconds": 105.0}
    assert data["by_role"]["second-reviewer"] == {"usd": 0.0, "unpriced_steps": 0, "input": 0, "cache_read": 0,
                                                  "cache_write": 0, "output": 0, "seconds": 0.0}
    assert data["by_stage"]["review"]["usd"] == 1.0 and data["by_role"]["reviewer"]["output"] == 4
    assert data["total"] == {"usd": 3.5, "unpriced_steps": 1, "input": 112, "cache_read": 222, "cache_write": 333,
                             "output": 445, "seconds": 135.0}


def test_json_needs_an_id(fixture_state, capsys):
    cfg, personas = fixture_state
    assert main(["status", "--json"], cfg=cfg, personas=personas) == 2


def test_no_items(tmp_path, capsys):
    cfg, personas = make_cfg(tmp_path)
    assert main(["status"], cfg=cfg, personas=personas) == 0
    lines = out(capsys)
    assert lines[0] == "usage:" and all(x.startswith("  ") for x in lines[1:])  # no item line, only the block


def test_the_cost_field_is_the_sum_of_the_steps(tmp_path, monkeypatch):
    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", reply("no last line", ONE_DOLLAR), reply("SPEC-CHECK 7: GO", ONE_DOLLAR))
    r.add("builder", reply("BUILD: BLOCKED - x", {**ONE_DOLLAR, "input": 125000}))
    machine.run_next(cfg, personas, "7")
    fields = tracker.make(cfg).get("7")["fields"]
    assert fields == {cfg["tracker"]["subagent_cost_field"]: 2.5}


# the repository of an item

def test_the_detail_shows_the_repo_when_it_is_set(fixture_state, capsys):
    cfg, personas = fixture_state
    main(["status", "7"], cfg=cfg, personas=personas)
    plain = out(capsys)
    st = state.load(cfg, "7")
    st["work"].update(repo="widget", url="https://github.com/example/widget.git")
    state.save(cfg, st)
    assert main(["status", "7"], cfg=cfg, personas=personas) == 0
    assert out(capsys) == [plain[0] + " repo=widget", *plain[1:]]
    assert main(["status"], cfg=cfg, personas=personas) == 0
    assert "repo=" not in "\n".join(out(capsys))  # the line of each item stays as it was


@pytest.mark.parametrize("old", [False, True])
def test_the_detail_has_nothing_extra_when_the_repo_is_null(fixture_state, capsys, old):
    cfg, personas = fixture_state
    if old:  # a state of before [repos]
        st = state.load(cfg, "7")
        del st["work"]["repo"], st["work"]["url"]
        state.save(cfg, st)
    assert main(["status", "7"], cfg=cfg, personas=personas) == 0
    lines = out(capsys)
    assert lines[0] == "7 stage=rework status=waiting state=waiting rounds=2/2 usd=3.5/40.0 hours=0.5/2.0"
    assert "repo=" not in "\n".join(lines)


# --- the disk line below the warning level ---

def test_disk_line_shows_only_below_twice_the_limit(fixture_state, capsys, monkeypatch):
    from wb import scratch

    cfg, personas = fixture_state
    home = cfg["state"]["home"]
    levels = {str(scratch.TMP): (199999, 10 ** 6), home: (10 ** 6, 1023)}
    monkeypatch.setattr(scratch, "statfs", lambda p: levels.get(str(p), (10 ** 9, 10 ** 9)))
    def disk_lines():  # only the disk lines: other blocks of the list (the usage block of main) may follow
        return [line for line in out(capsys) if line.startswith("disk")]

    assert main(["status"], cfg=cfg, personas=personas) == 0
    assert disk_lines() == [f"disk: {home} has 1023 MB free (the limit is 512 MB)",  # the lowest share first
                            "disk: /tmp has 199999 free inodes (the limit is 100000)"]
    levels.update({str(scratch.TMP): (200000, 10 ** 6), home: (10 ** 6, 1024)})  # at the warning level
    assert main(["status"], cfg=cfg, personas=personas) == 0
    assert disk_lines() == []
    levels[home] = (10 ** 6, 3)
    assert main(["status", "7"], cfg=cfg, personas=personas) == 0  # the detail and --json have no disk line
    assert main(["status", "7", "--json"], cfg=cfg, personas=personas) == 0
    assert "disk" not in capsys.readouterr().out


# the derived state and its details

END = "2026-11-20T08:00:00Z"


@pytest.fixture
def waits(fixture_state, tmp_path):
    """Item 9 waits at case 2 with a hold after item 8, after 1 step that ended at END; item 10 waits with no
    step, after a wait line."""
    cfg, personas = fixture_state
    folder = tmp_path / "run-9"
    folder.mkdir()
    (folder / "counters.json").write_text(json.dumps({"end": END}), encoding="utf-8")
    st = state.new("9")
    st.update(limits={"usd": 10.0, "hours": 1.0, "rounds": 2}, stage="build", status="waiting",
              question={"case": 2, "text": "Which\ncolour?", "run_folder": None,
                        "queued": {"reason": "later", "after": "8"}})
    st["steps"] = [{**step(1, "build", "builder", 1.0, (1, 1, 1, 1), 1.0), "run_folder": str(folder)}]
    state.save(cfg, st)
    other = state.new("10")
    other.update(limits={"usd": 10.0, "hours": 1.0, "rounds": 2}, stage="build", status="waiting",
                 question={"case": 3, "text": "High", "run_folder": None})
    state.save(cfg, other)
    lines = [{"v": 1, "time": "2026-11-19T07:00:00Z", "kind": "wait", "item": "10", "case": 3},
             {"v": 1, "time": "2026-11-19T07:30:00Z", "kind": "wait", "item": "9", "case": 2},
             {"v": 1, "time": "2026-11-19T07:40:00Z", "kind": "intake", "item": "10"}]
    (state.home(cfg) / "events.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    return cfg, personas


def test_phase_on_the_line_of_each_item(waits, capsys):
    cfg, personas = waits
    assert main(["status"], cfg=cfg, personas=personas) == 0
    items = [x for x in out(capsys) if " stage=" in x]  # the usage block of main follows the item lines
    assert [x.split(" rounds=")[0] for x in items] == [
        "10 stage=build status=waiting state=build-blocked", "7 stage=rework status=waiting state=waiting",
        "8 stage=delivery status=ready state=gate-pending", "9 stage=build status=waiting state=waiting"]


def test_phase_detail_lines_of_1_item(waits, capsys):
    cfg, personas = waits
    assert main(["status", "9"], cfg=cfg, personas=personas) == 0
    assert out(capsys)[1:] == [
        f"  step 1: build builder on fake-builder: OK usd=1.0 seconds=1.0 last line: X: OK (run folder:"
        f" {state.home(cfg).parent / 'run-9'})",
        "  question: case 2: Which colour?",
        "  waits for: case 2: Which colour?", f"  who: {cfg['owner']['name']}", "  blocked by: #8 (gate pending)",
        f"  since: {END}", "  next: python -m wb answer 9 --file <file>"]
    assert main(["status", "10"], cfg=cfg, personas=personas) == 0
    assert out(capsys)[1:] == [
        "  question: case 3: High", "  waits for: case 3: High", f"  who: {cfg['owner']['name']}",
        "  blocked by: none", "  since: 2026-11-19T07:00:00Z", "  next: python -m wb approve 10 high"]


def test_phase_since_comes_from_the_state_not_the_clock(waits, capsys, monkeypatch):
    import datetime as dt

    cfg, personas = waits

    class Later(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime(2030, 1, 1, tzinfo=tz)

    monkeypatch.setattr(dt, "datetime", Later)
    assert main(["status", "9", "--json"], cfg=cfg, personas=personas) == 0
    assert json.loads(capsys.readouterr().out)["phase"]["since"] == END


def test_phase_json_key(waits, capsys):
    cfg, personas = waits
    assert main(["status", "9", "--json"], cfg=cfg, personas=personas) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["phase"] == {"state": "waiting", "what": "case 2: Which colour?", "who": cfg["owner"]["name"],
                             "blockers": [{"id": "8", "state": "gate pending"}], "since": END,
                             "next": "python -m wb answer 9 --file <file>"}
    assert data["status"] == "waiting" and "by_stage" in data  # the costs stay


def test_phase_running_and_merged_have_no_detail_lines(fixture_state, capsys):
    cfg, personas = fixture_state
    st = state.load(cfg, "8")
    st["records"]["merge"] = {"sha": "0" * 40, "time": END, "by": "main"}
    state.save(cfg, st)
    assert main(["status", "8"], cfg=cfg, personas=personas) == 0
    lines = out(capsys)
    assert "state=merged" in lines[0] and not any(x.startswith(("  waits for:", "  next:")) for x in lines)


def test_phase_a_by_hand_item_is_merged(fixture_state, capsys):
    """Rework round 2: an item closed by hand shows the state of a merged item, with no detail lines."""
    cfg, personas = fixture_state
    st = state.load(cfg, "8")
    st["records"]["by_hand"] = {"note": "done at the host", "time": END}
    state.save(cfg, st)
    assert main(["status"], cfg=cfg, personas=personas) == 0
    assert [x.split(" rounds=")[0] for x in out(capsys) if x.startswith("8 ")] == [
        "8 stage=delivery status=ready state=merged"]
    assert main(["status", "8"], cfg=cfg, personas=personas) == 0
    lines = out(capsys)
    assert "state=merged" in lines[0] and not any(x.startswith(("  waits for:", "  next:")) for x in lines)
    assert main(["status", "8", "--json"], cfg=cfg, personas=personas) == 0
    assert json.loads(capsys.readouterr().out)["phase"]["state"] == "merged"
