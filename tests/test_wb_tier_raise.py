"""`wb approve <id> tier-medium|tier-high`, the owner raises the tier of an item before the merge."""

from __future__ import annotations

import io
import json
import sys

import pytest

from conftest import ROOT
from runner import UsageError
from test_wb_deliver import MERGE_SHA, Item
from test_wb_notify import at, nf  # noqa: F401 (a fixture)
from wb import cli, events, machine, notify, state
from wb.cli import main
from wb_fakes import HEAD, start

READY = "BUILD: READY " + HEAD
CR_CLEAN = "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"
SHA = "0123456789abcdef0123456789abcdef01234567"


class Terminal(io.StringIO):
    def isatty(self):
        return True


def approve(monkeypatch, capsys, cfg, kind, typed="7\n", stdin_cls=Terminal, head=None, item_id="7"):
    """The exit code and the last line after the prompt."""
    monkeypatch.setattr(sys, "stdin", stdin_cls(typed))
    code = main(["approve", item_id, kind] + ([] if head is None else ["--head", head]), cfg=cfg,
                personas={"roles": {}})
    return code, capsys.readouterr().out.split("Type the item id: ")[-1].splitlines()[-1]


def raises(cfg) -> list[dict]:
    path = state.home(cfg) / events.FILE
    lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
    return [e for e in lines if e["kind"] == "tier_raise"]


def state_bytes(cfg, item_id="7") -> bytes:
    return (state.item_dir(cfg, item_id) / "state.json").read_bytes()


def put(cfg, **values) -> None:
    st = state.load(cfg, "7")
    st.update(values)
    state.save(cfg, st)


@pytest.fixture
def ready(tmp_path, monkeypatch):
    """A Medium item at delivery, status ready: (cfg, personas, replies)."""
    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", "SPEC-CHECK 7: GO").add("builder", READY).add("reviewer", "REVIEW: CLOSE")
    r.add("second-reviewer", CR_CLEAN)
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"], st["tier"]) == ("delivery", "ready", "Medium")
    return cfg, personas, r


# AC 1: the raise


@pytest.mark.parametrize("old,kind,new,stage,status", [
    ("Medium", "tier-high", "High", "review", "running"),
    ("Medium", "tier-high", "High", "delivery", "ready"),
    ("Low", "tier-medium", "Medium", "delivery", "ready"),
    ("Low", "tier-high", "High", "review", "running")])
def test_a_raise_sets_the_tier_and_records_it(ready, monkeypatch, capsys, old, kind, new, stage, status):
    cfg, _, _ = ready
    put(cfg, tier=old, stage=stage, status=status)
    monkeypatch.setattr(sys, "stdin", Terminal("7\n"))
    assert main(["approve", "7", kind], cfg=cfg, personas={"roles": {}}) == 0
    out = capsys.readouterr().out
    assert out == f"Raise the tier of item 7 from {old} to {new}. Type the item id: WB: APPROVE OK 7 {kind} from {old}\n"
    st = state.load(cfg, "7")
    assert (st["tier"], st["stage"], st["status"], st["approvals"]) == (new, stage, status, [])
    (rec,) = st["records"]["tier_raises"]
    assert rec.pop("time").endswith("Z") and rec == {"from": old, "to": new, "by": "owner"}
    (ev,) = raises(cfg)
    assert (ev["item"], ev["from"], ev["to"], ev["by"]) == ("7", old, new, "owner")


def test_a_second_raise_adds_to_the_history(ready, monkeypatch, capsys):
    cfg, _, _ = ready
    put(cfg, tier="Low")
    assert approve(monkeypatch, capsys, cfg, "tier-medium")[0] == 0
    assert approve(monkeypatch, capsys, cfg, "tier-high") == (0, "WB: APPROVE OK 7 tier-high from Medium")
    st = state.load(cfg, "7")
    assert [(r["from"], r["to"]) for r in st["records"]["tier_raises"]] == [("Low", "Medium"), ("Medium", "High")]
    assert st["tier"] == "High" and len(raises(cfg)) == 2


# AC 2: the owner only


def test_a_raise_needs_a_terminal_and_the_typed_id(ready, monkeypatch, capsys):
    cfg, _, _ = ready
    before = state_bytes(cfg)
    assert approve(monkeypatch, capsys, cfg, "tier-high", stdin_cls=io.StringIO) == (
        1, "WB: APPROVE REFUSE 7 - wb approve needs a terminal: the owner types it")
    for typed in ("8\n", "\n", ""):
        assert approve(monkeypatch, capsys, cfg, "tier-high", typed=typed) == (
            1, "WB: APPROVE REFUSE 7 - the typed id is not the item id")
    assert state_bytes(cfg) == before and raises(cfg) == []


# AC 3: never lower, never after the merge


@pytest.mark.parametrize("tier,kind", [("High", "tier-medium"), ("High", "tier-high"), ("Medium", "tier-medium")])
def test_a_raise_never_lowers(ready, monkeypatch, capsys, tier, kind):
    cfg, _, _ = ready
    put(cfg, tier=tier)
    before = state_bytes(cfg)
    code, out = approve(monkeypatch, capsys, cfg, kind)
    assert (code, out) == (1, f"WB: APPROVE REFUSE 7 - the tier is already {tier}: wb never lowers a tier;"
                              " a lower tier is a new intake")
    assert state_bytes(cfg) == before and raises(cfg) == []


def test_a_raise_never_follows_the_merge(ready, monkeypatch, capsys):
    cfg, _, _ = ready
    st = state.load(cfg, "7")
    st["records"]["merge"] = {"sha": SHA, "by": "owner", "time": "2026-12-01T00:00:00Z"}
    state.save(cfg, st)
    before = state_bytes(cfg)
    assert approve(monkeypatch, capsys, cfg, "tier-high") == (
        1, "WB: APPROVE REFUSE 7 - item 7 is merged: the tier cannot change")
    assert "Type the item id" not in capsys.readouterr().out
    assert state_bytes(cfg) == before and raises(cfg) == []


def test_an_unknown_stored_tier_is_a_usage_error(ready, monkeypatch, capsys):
    cfg, _, _ = ready
    put(cfg, tier="Huge")
    monkeypatch.setattr(sys, "stdin", Terminal("7\n"))
    with pytest.raises(UsageError, match="unknown tier 'Huge'"):
        machine.approve(cfg, "7", "tier-high", None, sys.stdin, sys.stdout)


# AC 4: no head


@pytest.mark.parametrize("kind", ["tier-medium", "tier-high"])
def test_a_tier_kind_refuses_a_head(ready, monkeypatch, capsys, kind):
    cfg, _, _ = ready
    put(cfg, tier="Low")
    before = state_bytes(cfg)
    monkeypatch.setattr(sys, "stdin", Terminal("7\n"))
    assert main(["approve", "7", kind, "--head", "a" * 40], cfg=cfg, personas={"roles": {}}) == 1
    assert capsys.readouterr().out == "WB: APPROVE REFUSE 7 - a tier raise binds to no head: no --head\n"
    assert state_bytes(cfg) == before


# AC 5: a change while the owner types


@pytest.mark.parametrize("change", [
    lambda st: st["records"].update(merge={"sha": SHA, "by": "owner", "time": "2026-12-01T00:00:00Z"}),
    lambda st: st.update(tier="High")])
def test_a_change_while_the_owner_types_refuses(ready, monkeypatch, capsys, change):
    cfg, _, _ = ready

    class Typing(Terminal):
        def readline(self, *a):
            st = state.load(cfg, "7")
            change(st)
            state.save(cfg, st)
            return super().readline(*a)

    code, out = approve(monkeypatch, capsys, cfg, "tier-high", stdin_cls=Typing)
    assert (code, out) == (1, "WB: APPROVE REFUSE 7 - the item changed since the prompt: run wb approve again")
    st = state.load(cfg, "7")
    assert "tier_raises" not in st["records"] and raises(cfg) == []


@pytest.mark.parametrize("change", [
    lambda st: st["spec"].update(sha256="f" * 64),
    lambda st: st["work"].update(url="https://example.invalid/other.git")])
def test_a_new_intake_while_the_owner_types_refuses(ready, monkeypatch, capsys, change):
    """Rework 1, finding 1: a new spec or repository with the same tier and no merge record."""
    cfg, _, _ = ready

    class Typing(Terminal):
        def readline(self, *a):
            st = state.load(cfg, "7")
            change(st)
            state.save(cfg, st)
            return super().readline(*a)

    code, out = approve(monkeypatch, capsys, cfg, "tier-high", stdin_cls=Typing)
    assert (code, out) == (1, "WB: APPROVE REFUSE 7 - the item changed while you typed: run the command again")
    st = state.load(cfg, "7")
    assert st["tier"] == "Medium" and "tier_raises" not in st["records"] and raises(cfg) == []


def test_a_new_intake_that_also_changes_the_tier_gives_the_intake_refusal(ready, monkeypatch, capsys):
    """Rework 2, finding 2: the spec and URL compare comes before the tier and merge compare."""
    cfg, _, _ = ready

    class Typing(Terminal):
        def readline(self, *a):
            st = state.load(cfg, "7")
            st["spec"].update(sha256="f" * 64)
            st.update(tier="High")
            state.save(cfg, st)
            return super().readline(*a)

    code, out = approve(monkeypatch, capsys, cfg, "tier-high", stdin_cls=Typing)
    assert (code, out) == (1, "WB: APPROVE REFUSE 7 - the item changed while you typed: run the command again")
    st = state.load(cfg, "7")
    assert st["tier"] == "High" and "tier_raises" not in st["records"] and raises(cfg) == []


# a cached delivery gate: a raise makes the next wb deliver run the delivery calls again


def test_a_raise_after_a_gate_pass_and_a_failed_merge_runs_the_gate_again(tmp_path, monkeypatch, capsys):
    """Rework 2, finding 1: a Low gate pass is not reused for a Medium item."""
    item = Item(tmp_path, monkeypatch)
    item.set(tier="Low")
    item.api.merge_error = 405
    assert item.run().startswith("STOP the merge call failed: HTTP Error 405")
    head_dir = state.item_dir(item.cfg, "7") / "deliver" / item.head
    assert (head_dir / "gate.done").is_file() and item.calls("second_review") == []
    other = state.item_dir(item.cfg, "7") / "deliver" / ("e" * 40)  # an earlier head
    other.mkdir()
    (other / "gate.done").write_text('"x"', encoding="utf-8")
    (other / "gate.out").write_text("x", encoding="utf-8")
    item.set(status="ready", question=None)
    outs = sorted(p.name for p in head_dir.glob("*.out"))
    assert approve(monkeypatch, capsys, item.cfg, "tier-medium") == (0, "WB: APPROVE OK 7 tier-medium from Low")
    deliver_dir = state.item_dir(item.cfg, "7") / "deliver"
    assert list(deliver_dir.glob("*/*.done")) == []
    assert sorted(p.name for p in head_dir.glob("*.out")) == outs and (other / "gate.out").is_file()
    item.api.merge_error = None
    assert item.run() == f"MERGED {MERGE_SHA}"
    gates = [c["argv"] for c in item.calls("delivery_check") if c["argv"][0] == "gate"]
    assert len(gates) == 2 and gates[-1][gates[-1].index("--tier") + 1] == "Medium"
    assert len(item.calls("second_review")) == 1
    assert "second-review" in [c["argv"][-2] for c in item.calls("delivery_check") if c["argv"][0] == "record"]


# the event append fails: the state record is the source of truth


@pytest.mark.parametrize("fail", ["raise", "false"])
def test_a_failed_event_append_warns_after_the_ok_line(ready, monkeypatch, capsys, fail):
    """Rework 1, finding 2: the tier and its record stay; OK, then 1 WARN line, exit 0."""
    cfg, _, _ = ready

    def append(cfg, kind, item, **fields):
        if fail == "raise":
            raise OSError("disk full")
        return False  # events.append caught an OSError and wrote it to stderr

    monkeypatch.setattr(events, "append", append)
    monkeypatch.setattr(sys, "stdin", Terminal("7\n"))
    assert main(["approve", "7", "tier-high"], cfg=cfg, personas={"roles": {}}) == 0
    why = "disk full" if fail == "raise" else "the events file cannot be written"
    assert capsys.readouterr().out.split("Type the item id: ")[-1].splitlines() == [
        "WB: APPROVE OK 7 tier-high from Medium",
        f"WB: APPROVE WARN 7 - the tier_raise event is not written: {why}"]
    st = state.load(cfg, "7")
    assert st["tier"] == "High" and [(r["from"], r["to"]) for r in st["records"]["tier_raises"]] == [
        ("Medium", "High")]


# AC 6: deliver waits


def test_a_raised_item_makes_put_wait(tmp_path, monkeypatch, capsys):
    item = Item(tmp_path, monkeypatch)
    assert approve(monkeypatch, capsys, item.cfg, "tier-high") == (0, "WB: APPROVE OK 7 tier-high from Medium")
    assert item.run() == "WAIT a High tier item: the owner merges"
    st = item.state()
    assert "PUT" not in item.api.methods() and "merge" not in st["records"]


# AC 7: ADO Done


def test_a_merge_record_of_a_raised_item_waits_for_the_owner(ready, monkeypatch, capsys):
    cfg, _, _ = ready
    assert approve(monkeypatch, capsys, cfg, "tier-high")[0] == 0
    assert main(["record", "7", "merge", "--sha", SHA, "--by", "owner"], cfg=cfg, personas={"roles": {}}) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "DONE: owner (High tier)"
    assert state.load(cfg, "7")["records"]["merge"]["done"] == "owner: High tier"
    lines = (state.home(cfg) / events.FILE).read_text(encoding="utf-8").splitlines()
    (merge,) = [e for e in map(json.loads, lines) if e["kind"] == "merge"]
    assert (merge["tier"], merge["done"]) == ("High", "owner: High tier")


# AC 8: the build gate


def test_a_raise_at_the_build_stage_waits_at_case_3(tmp_path, monkeypatch, capsys):
    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", "SPEC-CHECK 7: GO").add("builder", "BUILD: BLOCKED - x")
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["question"]["case"]) == ("build", 2)
    assert approve(monkeypatch, capsys, cfg, "tier-high")[0] == 0
    machine.store(cfg, state.load(cfg, "7"), b"go on")
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"], st["question"]["case"]) == ("build", "waiting", 3)
    assert r.roles() == ["spec-checker", "builder"]


def test_a_raise_after_the_build_does_not_wait_at_case_3(ready, monkeypatch, capsys):
    cfg, personas, r = ready
    put(cfg, stage="review", status="running")
    assert approve(monkeypatch, capsys, cfg, "tier-high")[0] == 0
    r.add("reviewer", "REVIEW: CLOSE").add("second-reviewer", CR_CLEAN)
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"], st["tier"]) == ("delivery", "ready", "High")
    assert r.roles()[-2:] == ["second-reviewer", "reviewer"] and r.roles().count("builder") == 1


# AC 9: the docs


def test_the_docs_name_the_tier_raise():
    readme = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    assert "python -m wb approve <id> <tier-medium|tier-high>" in readme
    assert "python -m wb approve <id> <tier-medium|tier-high>" in cli.__doc__
    row = {line.split(" |", 1)[0]: line for line in readme.splitlines() if line.startswith("| `")}
    assert "`tier-medium`" in row["| `approve`"] and "`tier-high`" in row["| `approve`"]
    assert "`tier_raise`" in row["| `notify`"]
    assert "tier_raise" in cli.__doc__ and "tier_raise" in events.__doc__


# AC 10: quiet


def test_tier_raise_is_quiet(nf):  # noqa: F811
    cfg, pushes = nf
    assert "tier_raise" in notify.QUIET_KINDS
    events.append(cfg, "tier_raise", "7", **{"from": "Medium", "to": "High", "by": "owner"})
    assert notify.run(cfg, at(9)) == (0, 0, 0)
    assert notify.run(cfg, at(10)) == (0, 0, 0)
    assert pushes == []
