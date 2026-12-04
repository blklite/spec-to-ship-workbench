"""part a: `wb pages` writes waits.json, the owner's waits as data for the voice page."""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import ExitStack

import pytest

from wb import events, pages, pull, state
from wb.cli import main
from wb_fakes import make_cfg

BUILT = "2026-11-01T12:00:00Z"
OPTIONS = ["A) Keep the file.", "B) Use a table."]
REPLY = "I built AC 1.\n\nWhich store?\n" + "\n".join(OPTIONS) + "\n\nBUILD: BLOCKED - the store\n"
SPEC_REPLY = "Notes.\n\n# Questions\nWhich colour?\nA) Red.\nB) Blue.\nBUILD: BLOCKED - x\n"
LONG = "x" * 4000 + "y"  # the spec bounds a text at 4000 characters
FIELDS = {"id", "kind", "case", "text", "options", "qhash", "since", "queued", "blocks", "ref"}


def item(cfg, item_id, status, question=None, reply=None, end=None, **fields) -> dict:
    """A state of the item; with reply or end, 1 step whose run folder holds that reply.txt and counters.json."""
    st = state.new(item_id)
    st.update({"stage": "build", "status": status, "tier": "Medium",
               "limits": {"usd": 100.0, "hours": 4.0, "rounds": 2}, **fields})
    if reply is not None or end is not None:
        folder = state.home(cfg) / item_id / "runs" / "001-builder"
        folder.mkdir(parents=True)
        if reply is not None:
            (folder / "reply.txt").write_text(reply, encoding="utf-8")
        if end is not None:
            (folder / "counters.json").write_text(json.dumps({"end": end}), encoding="utf-8")
        st["steps"] = [{"n": 1, "stage": "build", "role": "builder", "run_folder": str(folder)}]
        question = {**question, "run_folder": str(folder)} if question else question
    st["question"] = question
    state.save(cfg, st)
    return st


@pytest.fixture
def home(tmp_path, monkeypatch):
    """1 wait of each kind, a case 1, 4 and a case 2 with no options, 1 queued wait after m1, 1 ready item m1 and
    1 ready item m2 in the feed's done. The feed's priority puts the ids out of id order."""
    monkeypatch.setattr(pages, "_utc", lambda: BUILT)
    cfg, personas = make_cfg(tmp_path)
    item(cfg, "q2", "waiting", {"case": 2, "text": "The build stopped: BUILD: BLOCKED - the store"}, REPLY,
         "2026-11-01T10:00:00Z")
    item(cfg, "sc", "waiting", {"case": 2, "text": "The spec check asked.", "spec_questions": True}, SPEC_REPLY)
    item(cfg, "c3", "waiting", {"case": 3, "text": "Approve the High tier."})
    item(cfg, "c4", "waiting", {"case": 4, "text": LONG})
    item(cfg, "c1", "waiting", {"case": 1, "text": "Case 1 stop."})
    item(cfg, "q0", "waiting", {"case": 2, "text": "Which colour?"})
    item(cfg, "b1", "waiting", {"case": 2, "text": "Held.", "queued": {"reason": "later", "after": "m1"}})
    item(cfg, "m1", "ready", end="2026-11-01T09:00:00+00:00")
    item(cfg, "m2", "ready")
    prio = {i: {"priority": n} for n, i in enumerate(("q2", "sc", "c3", "c4", "c1", "q0"), 1)}
    (state.home(cfg) / pages.FEED).write_text(json.dumps(
        {"written": BUILT, "done": ["m2"], "items": prio, "steps": []}), encoding="utf-8")
    return cfg, personas


def build(cfg, personas, out, **conf) -> dict:
    assert main(["pages", "--out", str(out)], cfg={**cfg, "pages": conf}, personas=personas) == 0
    return json.loads((out / "waits.json").read_text(encoding="utf-8"))


def by_id(data) -> dict:
    return {w["id"]: w for w in data["waits"]}


def test_waits_json_holds_each_wait_in_owner_order(home, tmp_path):
    data = build(*home, tmp_path / "pages")
    assert set(data) == {"built", "merges_known", "waits", "pileup"}
    assert data["built"] == BUILT and data["merges_known"] is True
    assert [w["id"] for w in data["waits"]] == ["q2", "sc", "c3", "c4", "c1", "q0", "m1", "b1"]  # m2 is done
    assert all(set(w) == FIELDS for w in data["waits"])
    w = by_id(data)
    assert {i: w[i]["kind"] for i in w} == {"q2": "question", "sc": "spec-check", "c3": "approval",
                                            "c4": "question", "c1": "question", "q0": "question",
                                            "m1": "merge", "b1": "question"}
    assert w["q2"]["options"] == OPTIONS and w["q2"]["since"] == "2026-11-01T10:00:00+00:00"
    assert w["sc"]["options"] == [] and w["sc"]["qhash"] is None
    assert w["sc"]["text"] == "Which colour?\nA) Red.\nB) Blue.\nBUILD: BLOCKED - x"  # the batch, as index.html
    assert w["c4"]["text"] == LONG[:4000] and w["c3"]["case"] == 3
    for i in ("sc", "c3", "c4", "c1", "q0", "b1", "m1"):
        assert w[i]["options"] == [] and w[i]["qhash"] is None, i
    assert w["m1"] == {"id": "m1", "kind": "merge", "case": None, "text": "", "options": [], "qhash": None,
                       "since": "2026-11-01T09:00:00+00:00", "queued": False, "blocks": ["b1"], "ref": None}
    assert [i for i in w if w[i]["queued"]] == ["b1"]
    assert [i for i in w if w[i]["blocks"]] == ["m1"] and w["c1"]["since"] is None


@pytest.mark.parametrize("question", [None, "q", ["q"]])
def test_a_wait_with_a_bad_question_is_a_question(home, tmp_path, question):
    item(home[0], "e1", "waiting", question)
    assert {k: v for k, v in by_id(build(*home, tmp_path / "pages"))["e1"].items() if k != "id"} == {
        "kind": "question", "case": None, "text": "", "options": [], "qhash": None, "since": None, "queued": False,
        "blocks": [], "ref": None}


@pytest.mark.parametrize("case", [3, 4])
def test_a_held_case_3_or_4_wait_needs_the_owner_now(home, tmp_path, case):
    item(home[0], "h3", "waiting", {"case": case, "text": "Held.", "queued": {"reason": "later", "after": "m1"}})
    ids = [w["id"] for w in build(*home, tmp_path / "pages")["waits"] if not w["queued"]]
    assert ids.index("h3") < ids.index("m1")  # in "Needs your input", before "Needs merge"


def test_with_no_feed_merges_are_not_known(home, tmp_path):
    (state.home(home[0]) / pages.FEED).unlink()
    data = build(*home, tmp_path / "pages")
    assert data["merges_known"] is False
    assert "merge" not in {w["kind"] for w in data["waits"]} and data["waits"][-1]["id"] == "b1"


def test_qhash_of_a_case_2_wait_passes_pull_check(home, tmp_path):
    cfg, personas = home
    w = by_id(build(cfg, personas, tmp_path / "pages"))["q2"]
    data = json.dumps({"id": w["id"], "qhash": w["qhash"], "option": "B"}).encode("utf-8")
    with ExitStack() as held:
        got = pull.check(cfg, data, held)
    assert isinstance(got, tuple) and got[1] == "B) Use a table."


def test_ref_of_each_wait_passes_pull_check_as_a_snooze(home, tmp_path):
    cfg, personas = home
    item(cfg, "hi", "ready", tier="High")  # pester opens a wait for a High tier ready with no merge record
    item(cfg, "hm", "ready", tier="High", records={"merge": {"by": "owner"}})
    w = by_id(build(cfg, personas, tmp_path / "pages"))
    assert w["hm"]["ref"] is None
    assert w["c4"]["ref"] == events.key(4, LONG) and len(w["c4"]["text"]) < len(LONG)  # the full text, not the cut
    assert w["hi"]["ref"] == events.key("ready", "hi") and w["m1"]["ref"] is None  # m1 is Medium: no pester wait
    for i in ("q2", "sc", "c3", "c4", "c1", "q0", "b1", "hi"):
        data = json.dumps({"id": i, "qhash": w[i]["ref"], "option": "S"}).encode("utf-8")
        with ExitStack() as held:
            got = pull.check(cfg, data, held)
        assert isinstance(got, tuple) and got[1] == ("snooze", w[i]["ref"]), i


PILE = {"since": "2026-11-01T11:30:00+00:00", "last": None, "refs": ["q2|aaaa", "c3|bbbb"]}


def test_pileup_copied(home, tmp_path):
    (state.home(home[0]) / pages.PESTER).write_text(json.dumps({"offset": 0, "waits": {}, "pileup": PILE}),
                                                     encoding="utf-8")
    assert build(*home, tmp_path / "pages")["pileup"] == PILE


@pytest.mark.parametrize("ps", [None, {"offset": 0, "pileup": None}, {"pileup": ["x"]}, [PILE]])
def test_pileup_null_when_none(home, tmp_path, ps):
    if ps is not None:
        (state.home(home[0]) / pages.PESTER).write_text(json.dumps(ps), encoding="utf-8")
    assert build(*home, tmp_path / "pages")["pileup"] is None


@pytest.mark.parametrize("bad", ["{not json", "\xff", "fifo"])
def test_pileup_null_when_not_json(home, tmp_path, bad):
    path = state.home(home[0]) / pages.PESTER
    if bad == "fifo":
        os.mkfifo(path)  # an open would hang the build
    else:
        path.write_bytes(bad.encode("latin-1"))
    assert build(*home, tmp_path / "pages")["pileup"] is None


def test_pileup_null_when_nested_too_deep(home, tmp_path):
    (state.home(home[0]) / pages.PESTER).write_text('{"pileup": ' + "[" * 10000 + "]" * 10000 + "}",
                                                     encoding="utf-8")
    assert build(*home, tmp_path / "pages")["pileup"] is None


def test_pileup_null_when_above_the_size_bound(home, tmp_path):
    padded = json.dumps({"pileup": PILE}) + " " * 1024 * 1024  # good JSON in its first 1 MB: only the bound drops it
    (state.home(home[0]) / pages.PESTER).write_text(padded, encoding="utf-8")
    assert build(*home, tmp_path / "pages")["pileup"] is None


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_pileup_null_when_a_number_is_not_finite(home, tmp_path, number):
    (state.home(home[0]) / pages.PESTER).write_text('{"pileup": {"since": "x", "last": %s, "refs": []}}' % number,
                                                     encoding="utf-8")
    out = tmp_path / "pages"
    assert build(*home, out)["pileup"] is None
    json.loads((out / "waits.json").read_text(encoding="utf-8"), parse_constant=lambda c: pytest.fail(c))


def test_waits_json_in_marker(home, tmp_path):
    out = tmp_path / "pages"
    build(*home, out)
    assert "waits.json" in (out / pages.MARKER).read_text(encoding="utf-8").split("\n")


def test_waits_json_holds_no_key_token_or_host(home, tmp_path):
    cfg, personas = home
    key = "-".join(["k3y", "720", hashlib.sha256(b"voice").hexdigest()[:12]])  # built at run time: no file holds it
    host = ".".join(["h0st", hashlib.sha256(b"host").hexdigest()[:8], "example"])
    out = tmp_path / "pages"
    build(cfg, personas, out, theme_key=key, wb_host=host, wb_command="wb")
    text = (out / "waits.json").read_text(encoding="utf-8").lower()
    for word in (key.lower(), host.lower(), "key", "token"):
        assert word not in text, word
    assert "wb approve" not in text and "github.com" not in text  # no copy line and no PR URL


def test_waits_json_holds_no_tag(home, tmp_path):
    cfg, personas = home
    evil = '<script>alert("x")</script> & </b>'
    item(cfg, "e1", "waiting", {"case": 1, "text": evil})
    out = tmp_path / "pages"
    data = build(cfg, personas, out)
    text = (out / "waits.json").read_text(encoding="utf-8")
    assert "<" not in text and ">" not in text and "&" not in text
    assert by_id(data)["e1"]["text"] == evil
