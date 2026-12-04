"""per-tier runner choice (`tier_runners`) for roles other than builder."""

from __future__ import annotations

import pytest

from test_wb_builders import NEON, option_setup
from test_wb_low_trial import CODEX, low_setup
from test_wb_machine import CLOSE, DONE, REWORK, happy, put, run
from wb import machine, state
from wb_fakes import GOOD_SPEC_TEXT, start

S = "s"
REVIEWER_TIERS = {"Low": S, "Medium": S}


def tier_item(tmp_path, monkeypatch, tier="Medium", tier_runners=REVIEWER_TIERS, extra_checks=None):
    """An item after intake with `[runners.s]` and `[roles.reviewer].tier_runners`; steps on `s` take the
    reviewer's reply script through the real fake adapter."""
    text = GOOD_SPEC_TEXT.replace("**Tier:** Medium", f"**Tier:** {tier}")
    if extra_checks:
        text = text.replace("The tests and the review.", extra_checks)
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=text)
    cfg["runners"][S] = dict(cfg["runners"]["fake-reviewer"])
    if tier_runners is not None:
        personas["roles"]["reviewer"]["tier_runners"] = dict(tier_runners)
    if tier == "High":
        st = state.load(cfg, "7")
        st["approvals"].append({"kind": "high", "head": machine.head(st["work"]["folder"]),
                                "time": "2026-11-27T00:00:00Z"})
        state.save(cfg, st)
    step = machine.run_step
    monkeypatch.setattr(machine, "run_step", lambda folder, prompt, timeout, runner, out, *, cfg=None: step(
        folder, prompt, timeout, "fake-reviewer" if runner == S else runner, out, cfg=cfg))
    return cfg, personas, r


@pytest.mark.parametrize("tier", ["Low", "Medium"])
def test_tier_runners_low_and_medium_reviewer_steps_run_on_the_tier_runner(tmp_path, monkeypatch, tier):
    cfg, personas, r = tier_item(tmp_path, monkeypatch, tier=tier)
    st = run((cfg, personas, happy(r)))
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    assert [s["runner"] for s in st["steps"] if s["role"] == "reviewer"] == [S]


def test_tier_runners_high_keeps_runner(tmp_path, monkeypatch):
    cfg, personas, r = tier_item(tmp_path, monkeypatch, tier="High")
    st = run((cfg, personas, happy(r)))
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    assert [s["runner"] for s in st["steps"] if s["role"] == "reviewer"] == ["fake-reviewer"]


@pytest.mark.parametrize("tier,checks", [
    ("Low", "The tests and the review. Codex second review."),
    ("Medium", None),
    ("High", None),
])
def test_tier_runners_second_reviewer_keeps_its_runner(tmp_path, monkeypatch, tier, checks):
    cfg, personas, r = tier_item(tmp_path, monkeypatch, tier=tier, extra_checks=checks)
    st = run((cfg, personas, happy(r)))
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    assert [s["runner"] for s in st["steps"] if s["role"] == "second-reviewer"] == ["fake-second-reviewer"]
    expected_reviewer = S if tier in ("Low", "Medium") else "fake-reviewer"
    assert [s["runner"] for s in st["steps"] if s["role"] == "reviewer"] == [expected_reviewer]


@pytest.mark.parametrize("tier_runners", [None, {}])
@pytest.mark.parametrize("tier", ["Low", "Medium", "High"])
def test_no_tier_runners_or_empty_table_is_as_before(tmp_path, monkeypatch, tier, tier_runners):
    cfg, personas, r = tier_item(tmp_path, monkeypatch, tier=tier, tier_runners=tier_runners)
    st = run((cfg, personas, happy(r)))
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    assert [(s["role"], s["runner"]) for s in st["steps"]] == [(s["role"], f"fake-{s['role']}") for s in st["steps"]]


def test_tier_runners_rework_rereview_same_runner(tmp_path, monkeypatch):
    cfg, personas, r = tier_item(tmp_path, monkeypatch, tier="Medium")
    st = run((cfg, personas, happy(r.add("reviewer", REWORK, CLOSE).add("rework", DONE))))
    assert (st["stage"], st["status"], st["rounds_used"]) == ("delivery", "ready", 1)
    assert [s["runner"] for s in st["steps"] if s["role"] == "reviewer"] == [S, S]
    assert [s["runner"] for s in st["steps"] if s["role"] == "second-reviewer"] == [
        "fake-second-reviewer", "fake-second-reviewer"]
    assert [s["runner"] for s in st["steps"] if s["role"] == "rework"] == ["fake-rework"]


def test_tier_runners_works_on_other_non_builder_roles(tmp_path, monkeypatch):
    cfg, personas, r = tier_item(tmp_path, monkeypatch, tier="Medium", tier_runners=None)
    cfg["runners"]["s-rework"] = dict(cfg["runners"]["fake-rework"])
    personas["roles"]["rework"]["tier_runners"] = {"Medium": "s-rework"}
    step = machine.run_step
    monkeypatch.setattr(machine, "run_step", lambda folder, prompt, timeout, runner, out, *, cfg=None: step(
        folder, prompt, timeout, "fake-rework" if runner == "s-rework" else runner, out, cfg=cfg))
    st = run((cfg, personas, happy(r.add("reviewer", REWORK, CLOSE).add("rework", DONE))))
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    assert [s["runner"] for s in st["steps"] if s["role"] == "rework"] == ["s-rework"]
    assert machine.builder_runner(cfg, personas, put(cfg, "8", runner=None, tier="High"), "rework") == "fake-rework"


def test_tier_runners_builder_choice_unchanged(tmp_path):
    cfg, personas = option_setup(tmp_path)
    cfg["runners"][S] = dict(cfg["runners"]["fake-reviewer"])
    personas["roles"]["reviewer"]["tier_runners"] = dict(REVIEWER_TIERS)
    assert machine.builder_runner(cfg, personas, put(cfg, "1", runner=None, tier="Low"), "builder") == NEON
    assert machine.builder_runner(cfg, personas, put(cfg, "2", runner=None, tier="High"), "builder") == "fake-builder"
    del personas["roles"]["builder"]["option_runner"]
    assert machine.builder_runner(cfg, personas, put(cfg, "3", runner=None, tier="Low"), "builder") == "fake-small"

    low_dir = tmp_path / "low"
    low_dir.mkdir()
    cfg2, personas2 = low_setup(low_dir)
    cfg2["runners"][S] = dict(cfg2["runners"]["fake-reviewer"])
    personas2["roles"]["reviewer"]["tier_runners"] = dict(REVIEWER_TIERS)
    assert machine.builder_runner(cfg2, personas2, put(cfg2, "4", runner=None, tier="Low"), "builder") == CODEX
    assert machine.builder_runner(cfg2, personas2, put(cfg2, "4", runner=None, tier="Low"), "reviewer") == S


def test_tier_runners_guard_follows_the_tier_runner(tmp_path, monkeypatch):
    cfg, personas, r = tier_item(tmp_path, monkeypatch, tier="Low")
    cfg["runners"][S]["guard"] = True  # fake-reviewer has no guard
    scans = []
    monkeypatch.setattr(machine, "guard_stop", lambda cfg, st, what, extra=(): scans.append(what) or (
        "Before the reviewer step, a hit." if what == "the reviewer step" else None))
    st = run((cfg, personas, happy(r)))
    assert scans == ["the push", "the reviewer step"]
    assert (st["stage"], st["status"]) == ("review", "waiting")
    assert st["question"]["text"] == "Before the reviewer step, a hit."
