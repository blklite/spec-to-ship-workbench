"""The derived state of an item (wb/phase.py): AC 1, the 10 rules; AC 2, the Build after line; AC 6, run-next."""

from __future__ import annotations

import sys

import pytest

from wb import phase, run, state
from wb.cli import main
from wb_fakes import make_cfg

SHA = "0" * 40
MERGE = {"sha": SHA, "time": "2026-11-20T10:00:00Z", "by": "main"}
GATE = {"head": SHA, "time": "2026-11-20T09:00:00Z"}


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path)[0]


def item(cfg, item_id, stage="build", status="running", spec=None, **fields) -> dict:
    st = state.new(item_id)
    st.update(stage=stage, status=status, limits={"usd": 100.0, "hours": 4.0, "rounds": 2}, **fields)
    if spec is not None:
        path = state.home(cfg).parent / f"spec-{item_id}.md"
        path.write_text(spec, encoding="utf-8")
        st["spec"]["path"] = str(path)
    state.save(cfg, st)
    return st


def of(cfg, item_id) -> dict:
    items = [state.load(cfg, p.parent.name) for p in sorted(state.home(cfg).glob("*/state.json"))]
    return phase.phase(cfg, state.load(cfg, item_id), items)


def wait(case=2, **extra) -> dict:
    return {"case": case, "text": "Which colour?", "run_folder": None, **extra}


# AC 1: 1 test for each rule


def test_state_of_rule_1_a_merge_with_an_open_live_step_is_deploy_blocked(cfg):
    item(cfg, "1", "delivery", "ready", records={"merge": MERGE, "gates": [GATE],
                                                "live": [{"text": "a", "time": "T", "done": "T2"},
                                                         {"text": "run the deploy", "time": "T", "done": None}]})
    ph = of(cfg, "1")
    assert (ph["state"], ph["who"]) == ("deploy blocked", "main session")
    assert ph["next"] == "python -m wb record 1 live --done='run the deploy'"
    assert ph["since"] == MERGE["time"]  # no step end, no wait line: the merge time


def test_state_of_rule_2_a_merge_with_no_open_live_step_is_merged(cfg):
    item(cfg, "1", "delivery", "ready", records={"merge": MERGE, "live": [{"text": "a", "time": "T", "done": "T2"}]})
    item(cfg, "2", "delivery", "ready", records={"merge": MERGE})
    assert of(cfg, "1") == {"state": "merged", "what": None, "who": None, "blockers": None, "since": None,
                            "next": None}
    assert of(cfg, "2")["state"] == "merged"  # a merge with no steps


def test_state_of_rule_3_ready_is_gate_or_merge_pending(cfg):
    item(cfg, "1", "delivery", "ready")
    item(cfg, "2", "delivery", "ready", records={"gates": [GATE]})
    item(cfg, "3", "delivery", "ready", tier="High", records={"gates": [GATE]})
    item(cfg, "4", "delivery", "ready", records={"gates": []})
    assert (of(cfg, "1")["state"], of(cfg, "1")["who"]) == ("gate pending", "main session")
    assert (of(cfg, "2")["state"], of(cfg, "2")["who"]) == ("merge pending", "main session")
    assert (of(cfg, "3")["state"], of(cfg, "3")["who"]) == ("merge pending", cfg["owner"]["name"])
    assert of(cfg, "4")["state"] == "gate pending"


def test_state_of_rule_4_a_wait_with_spec_questions_is_spec_blocked(cfg):
    item(cfg, "1", "spec-check", "waiting", question=wait(spec_questions=True))
    ph = of(cfg, "1")
    assert (ph["state"], ph["who"]) == ("spec blocked", cfg["owner"]["name"])
    assert ph["next"] == "amend the spec, then python -m wb intake <spec> --id 1"
    assert ph["what"] == "case 2: Which colour?"


def test_state_of_rule_5_a_case_3_wait_is_build_blocked(cfg):
    item(cfg, "1", "build", "waiting", question=wait(3))
    ph = of(cfg, "1")
    assert (ph["state"], ph["who"], ph["next"]) == ("build blocked", cfg["owner"]["name"],
                                                    "python -m wb approve 1 high")


def test_state_of_rule_6_another_wait_is_waiting_with_its_case(cfg):
    item(cfg, "1", "build", "waiting", question=wait(4, text="x " * 100))
    item(cfg, "2", "build", "waiting", question=wait(queued={"reason": "later", "after": "3"}))
    item(cfg, "3", "delivery", "ready")
    one, two = of(cfg, "1"), of(cfg, "2")
    assert (one["state"], one["who"], one["next"]) == ("waiting", cfg["owner"]["name"],
                                                       "python -m wb answer 1 --file <file>")
    assert one["what"].startswith("case 4: x x") and len(one["what"]) == 120 and one["blockers"] == []
    assert two["state"] == "waiting" and two["blockers"] == [{"id": "3", "state": "gate pending"}]


def test_state_of_rule_7_running_with_a_live_pid_is_running(cfg, monkeypatch):
    item(cfg, "1")
    monkeypatch.setattr(run, "holder", lambda path: 4242 if path == run.lock_path(cfg, "1") else None)
    assert of(cfg, "1")["state"] == "running"


def test_state_of_rule_8_an_unmerged_build_after_item_is_build_blocked(cfg):
    item(cfg, "1", spec="**Build after:** #2.\n")
    item(cfg, "2", "spec-check", "waiting", question=wait())
    ph = of(cfg, "1")
    assert (ph["state"], ph["who"]) == ("build blocked", "#2")
    assert ph["blockers"] == [{"id": "2", "state": "waiting"}]


def test_state_of_rule_9_running_at_build_or_rework_is_ready_to_build(cfg):
    item(cfg, "1")
    item(cfg, "2", "rework")
    for item_id in ("1", "2"):
        ph = of(cfg, item_id)
        assert (ph["state"], ph["who"], ph["next"]) == ("ready to build", "main session",
                                                        f"python -m wb run-next {item_id}")


def test_state_of_rule_10_other_running_is_queued(cfg):
    item(cfg, "1", "spec-check")
    ph = of(cfg, "1")
    assert (ph["state"], ph["who"], ph["next"]) == ("queued", "main session", None)
    assert ph["what"] == "stage spec-check: the next step can start"


def test_state_of_a_hand_edited_state_falls_back_to_the_status(cfg):
    st = {"id": "1", "status": "odd", "question": "x", "records": [], "stage": "build"}
    assert phase.phase(cfg, st, [])["state"] == "odd"
    st.update(status="waiting")
    assert phase.phase(cfg, st, [])["state"] == "waiting"


# AC 2: the Build after line


def test_build_after_a_merge_record_frees_the_item(cfg):
    item(cfg, "1", spec="**Build after:** #2 and #3. #4 is not named.\n")
    item(cfg, "2", "delivery", "ready", records={"merge": MERGE})
    item(cfg, "3", "delivery", "ready")
    item(cfg, "4", "delivery", "ready")
    assert (of(cfg, "1")["state"], of(cfg, "1")["who"]) == ("build blocked", "#3")
    st = state.load(cfg, "3")
    st["records"]["merge"] = MERGE
    state.save(cfg, st)
    ph = of(cfg, "1")
    assert ph["state"] == "ready to build"
    assert ph["blockers"] == [{"id": "2", "state": "merged"}, {"id": "3", "state": "merged"}]


def test_build_after_an_unknown_id_does_not_block(cfg):
    item(cfg, "1", spec="**Build after:** #999.\n")
    item(cfg, "2", "spec-check", spec="Build after: #999\n")
    one = of(cfg, "1")
    assert one["state"] == "ready to build" and one["blockers"] == [{"id": "999", "state": "unknown"}]
    assert of(cfg, "2")["state"] == "queued"


def test_build_after_2_items_that_name_each_other_end(cfg):
    item(cfg, "1", spec="**Build after:** #2.\n")
    item(cfg, "2", spec="**Build after:** #1.\n")
    assert of(cfg, "1")["blockers"] == [{"id": "2", "state": "build blocked"}]


def test_build_after_is_the_parser_of_pester(tmp_path):
    spec = tmp_path / "s.md"
    for text, ids in (("# T\n\n**Build after:** #7. #8 edits the same file.\n", ["7"]),
                      ("**Build after:** #7 and #9\n", ["7", "9"]), ("**Build after:** none. #7 is later.\n", []),
                      ("no line\n", [])):
        spec.write_text(text, encoding="utf-8")
        assert phase.after(spec) == ids, text
    with pytest.raises(OSError):
        phase.after(tmp_path / "missing.md")


# AC 6: run-next does not enforce Build after


def test_run_next_starts_a_build_blocked_item(cfg, monkeypatch, capsys):
    item(cfg, "1", spec="**Build after:** #2.\n")
    item(cfg, "2", "delivery", "ready")
    assert of(cfg, "1")["state"] == "build blocked"
    spawned = []
    monkeypatch.setattr(run, "spawn", lambda argv, log: spawned.append(argv))
    assert main(["run-next", "1"], cfg=cfg, personas={"roles": {}}) == 0
    assert capsys.readouterr().out.startswith("WB: STARTED 1")
    assert spawned == [[sys.executable, "-m", "wb", "run-next", "1", "--foreground"]]


# The repairs of the self review


def test_review_a_budget_stop_names_intake_not_answer(cfg):
    item(cfg, "1", "build", "waiting", question=wait(1, budget=True))
    assert of(cfg, "1")["next"] == "raise the limits in the spec, then python -m wb intake <spec> --id 1"


def test_review_the_done_text_is_shell_quoted(cfg):
    item(cfg, "1", "delivery", "ready", records={"merge": MERGE, "live": [
        {"text": 'check "health" $(x)', "time": "T", "done": None}, {"text": "y", "time": "T", "done": ""}]})
    assert of(cfg, "1")["next"] == """python -m wb record 1 live --done='check "health" $(x)'"""
    item(cfg, "2", "delivery", "ready", records={"merge": MERGE, "live": [{"text": "y", "time": "T", "done": ""}]})
    assert of(cfg, "2")["state"] == "merged"  # open is done null, as for wb record live --done


@pytest.mark.parametrize("text", ["--deploy", "-x", "run the deploy", 'check "health" $(x)'])
def test_rework_the_done_command_runs_for_a_text_that_starts_with_a_dash(cfg, capsys, text):
    """The next of deploy blocked, run as printed, closes the step: argparse takes `--done=<text>` for any text."""
    import shlex
    item(cfg, "1", "delivery", "ready", records={"merge": MERGE, "gates": [GATE]})
    assert main(["record", "1", "live", f"--open={text}"], cfg=cfg, personas={"roles": {}}) == 0
    ph = of(cfg, "1")
    assert ph["state"] == "deploy blocked"
    argv = shlex.split(ph["next"])
    assert argv[:3] == ["python", "-m", "wb"]
    try:
        code = main(argv[3:], cfg=cfg, personas={"roles": {}})
    except SystemExit as e:  # argparse refuses the command
        code = e.code
    assert code == 0 and of(cfg, "1")["state"] == "merged"


def test_review_status_lists_a_hand_edited_id(cfg, capsys):
    item(cfg, "1")
    path = state.item_dir(cfg, "1") / "state.json"
    path.write_text(path.read_text(encoding="utf-8").replace('"id": "1"', '"id": 34'), encoding="utf-8")
    assert main(["status"], cfg=cfg, personas={"roles": {}}) == 0
    assert capsys.readouterr().out.startswith("34 stage=build status=running state=ready-to-build ")


def test_review_record_live_refuses_a_live_value_that_is_not_a_list(cfg, capsys):
    item(cfg, "1", "delivery", "ready", records={"live": {}})
    assert main(["record", "1", "live", "--open", "x"], cfg=cfg, personas={"roles": {}}) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "WB: RECORD REFUSE 1 - records.live is not a list"


# Rework round 2: an item closed by hand (wb record by-hand) is closed as a merged item


BY_HAND = {"note": "done at the host", "time": "2026-11-21T10:00:00Z"}


def test_state_of_a_by_hand_item_is_the_state_of_a_merged_item(cfg):
    """The records of a hand-edited state can hold by_hand with no merge record: the close alone decides."""
    item(cfg, "1", "delivery", "ready", records={"by_hand": BY_HAND})
    item(cfg, "2", "delivery", "ready", records={"by_hand": BY_HAND,
                                                "live": [{"text": "deploy", "time": "T", "done": None}]})
    item(cfg, "3", spec="**Build after:** #1.\n")
    assert of(cfg, "1") == {"state": "merged", "what": None, "who": None, "blockers": None, "since": None,
                            "next": None}
    ph = of(cfg, "2")
    assert (ph["state"], ph["since"]) == ("deploy blocked", BY_HAND["time"])  # the close time, as the merge time
    ph = of(cfg, "3")
    assert ph["state"] == "ready to build" and ph["blockers"] == [{"id": "1", "state": "merged"}]
