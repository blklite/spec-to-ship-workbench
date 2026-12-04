"""a merge record marks a Low or Medium item with no live step Done-due, else the Done is the owner's."""

from __future__ import annotations

import json

import pytest

from wb import events, state
from wb.cli import main
from wb_fakes import make_cfg

SHA = "0123456789abcdef0123456789abcdef01234567"
SPEC = "# An item\n\n**Tier:** {tier}. **Size:** Small.\n{live}\n## Story\n\nText with `**Live steps:** x` in code.\n"


@pytest.fixture
def item(tmp_path):
    """make(id, tier, live line or None, write the spec): the cfg, with 1 item at delivery."""
    cfg, _ = make_cfg(tmp_path)

    def make(item_id="812", tier="Medium", live="**Live steps:** none", spec=True, path=None):
        path = path or tmp_path / f"spec-{item_id}.md"
        if spec:
            path.write_text(SPEC.format(tier=tier, live=live or ""), encoding="utf-8")
        st = state.new(item_id)
        st.update(stage="delivery", status="ready", tier=tier, spec={"path": str(path), "sha256": "0" * 64})
        state.save(cfg, st)
        return cfg
    return make


def wb(cfg, item_id, *args) -> int:
    return main(["record", item_id, *args], cfg=cfg, personas={"roles": {}})


def merge(cfg, item_id="812") -> str:
    assert wb(cfg, item_id, "merge", "--sha", SHA, "--by", "main") == 0
    return state.load(cfg, item_id)["records"]["merge"]["done"]


# AC 1: the rule


@pytest.mark.parametrize("tier", ["Low", "Medium"])
@pytest.mark.parametrize("live", ["**Live steps:** none", "**Live steps:**  NONE ", "**Live steps:** None"])
def test_a_merge_of_a_low_or_medium_item_with_live_steps_none_is_done_due(item, tier, live):
    assert merge(item(tier=tier, live=live)) == "due"


@pytest.mark.parametrize("kw, reason", [
    ({"tier": "High"}, "High tier"),
    ({"live": "**Live steps:** a deploy of the site"}, "live steps in the spec"),
    ({"live": "**Live steps:** none yet"}, "live steps in the spec"),
    ({"live": "**Live steps:** none."}, "live steps in the spec"),
    ({"live": "**Live steps:** none\n**Live steps:** a deploy"}, "live steps in the spec"),
    ({"live": "**Live steps:**"}, "live steps in the spec"),
    ({"live": None}, "no Live steps line"),
    ({"live": "`**Live steps:** none`"}, "no Live steps line"),
    ({"item_id": "767l"}, "a part id"),
    ({"item_id": "0812"}, "a part id"),
    ({"item_id": "767l", "tier": "High", "spec": False}, "a part id"),
    ({"tier": "High", "spec": False}, "High tier"),
    ({"spec": False}, "the spec is gone"),
    ({"spec": False, "live": None}, "the spec is gone"),
])
def test_a_merge_gives_the_owner_reason_for_each_case(item, kw, reason):
    cfg = item(**kw)
    assert merge(cfg, kw.get("item_id", "812")) == f"owner: {reason}"


def test_a_spec_that_can_not_be_read_is_gone(item, tmp_path):
    bad = tmp_path / "bad.md"
    bad.write_bytes(b"**Live steps:** none\n\xff\n")
    assert merge(item(spec=False, path=bad)) == "owner: the spec is gone"
    assert merge(item(spec=False, path=tmp_path)) == "owner: the spec is gone"  # a folder: an OSError


def test_an_open_live_step_makes_the_done_the_owners_and_a_closed_one_does_not(item):
    cfg = item()
    assert wb(cfg, "812", "live", "--open", "a deploy") == 0
    assert merge(cfg) == "owner: an open live step"
    assert wb(cfg, "812", "live", "--done", "a deploy") == 0
    assert merge(cfg) == "due"  # a new merge record computes done again


# AC 2: the record, the event and the output


def test_wb_record_merge_saves_done_writes_it_in_the_merge_event_and_prints_the_done_line(item, capsys):
    cfg = item()
    assert merge(cfg) == "due"
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD OK 812 merge", "DONE: due ADO #" "812"]
    assert wb(cfg, "812", "merge", "--sha", SHA, "--by", "owner") == 0
    item(item_id="813", tier="High")
    assert merge(cfg, "813") == "owner: High tier"
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD OK 812 merge", "DONE: due ADO #" "812",
                                                    "WB: RECORD OK 813 merge", "DONE: owner (High tier)"]
    rows = [json.loads(x) for x in (state.home(cfg) / events.FILE).read_text(encoding="utf-8").splitlines()]
    got = [{k: v for k, v in x.items() if k not in ("v", "time")} for x in rows if x["kind"] == "merge"]
    new = {"repo": "default", "pr": None}  # the fields of the daily summary
    assert got == [{"kind": "merge", "item": "812", "sha": SHA, "by": "main", "done": "due", **new, "tier": "Medium",
                    "ado": 812},
                   {"kind": "merge", "item": "812", "sha": SHA, "by": "owner", "done": "due", **new, "tier": "Medium",
                    "ado": 812},
                   {"kind": "merge", "item": "813", "sha": SHA, "by": "main", "done": "owner: High tier", **new,
                    "tier": "High", "ado": 813}]


# AC 3: a later live step


def test_a_live_step_opened_on_a_done_due_item_prints_a_note_and_gives_the_done_back_to_the_owner(item, capsys):
    cfg = item()
    assert merge(cfg) == "due"
    capsys.readouterr()
    assert wb(cfg, "812", "live", "--open", "a deploy") == 0
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD OK 812 live",
                                                    "NOTE: item 812 was Done-due; set ADO back to the owner"]
    assert state.load(cfg, "812")["records"]["merge"]["done"] == "owner: an open live step"
    assert wb(cfg, "812", "live", "--done", "a deploy") == 0  # the close does not give back due
    assert wb(cfg, "812", "live", "--open", "another") == 0
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD OK 812 live", "WB: RECORD OK 812 live"]
    assert state.load(cfg, "812")["records"]["merge"]["done"] == "owner: an open live step"


@pytest.mark.parametrize("kw", [{"tier": "High"}, {"merged": False}])
def test_a_live_step_on_an_item_that_is_not_done_due_prints_no_note_and_changes_no_done(item, capsys, kw):
    cfg = item(tier=kw.get("tier", "Medium"))
    if kw.get("merged", True):
        assert merge(cfg) == "owner: High tier"
    capsys.readouterr()
    assert wb(cfg, "812", "live", "--open", "a deploy") == 0
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD OK 812 live"]
    assert (state.load(cfg, "812")["records"].get("merge") or {}).get("done") in (None, "owner: High tier")
