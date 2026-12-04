"""(Bug #931): wb answer at a spec-check stop, with a delta check."""

from __future__ import annotations

import difflib
import hashlib
import json

import pytest

from conftest import ROOT
from wb import events, machine, notify, spec_answer, state
from wb.cli import main
from wb_fakes import GOOD_SPEC_TEXT, HEAD, SPEC, start

ASK = "SPEC-CHECK 7: QUESTIONS - 2 questions"
GO = "SPEC-CHECK 7: GO"
READY = "BUILD: READY " + HEAD
CR_CLEAN = "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"
WORDING = "1. wording: say Hello, not Hi\n\n2. wording: the start page is the home page\n"
HIGH = GOOD_SPEC_TEXT.replace("**Tier:** Medium", "**Tier:** High")


def asked(tmp_path, monkeypatch, spec_text=None):
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=spec_text)
    r.add("spec-checker", ASK)
    st = machine.run_next(cfg, personas, "7")
    assert st["question"]["spec_questions"] and st["status"] == "waiting"
    return cfg, personas, r


def answer(cfg, personas, tmp_path, text, capsys=None) -> tuple[int, str]:
    f = tmp_path / "answer.md"
    f.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
    try:
        code = main(["answer", "7", "--file", str(f)], cfg=cfg, personas=personas)
    except SystemExit as e:
        code = e.code
    return code, (capsys.readouterr() if capsys else None)


def event_lines(cfg) -> list[dict]:
    path = state.home(cfg) / events.FILE
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def snapshot(cfg) -> dict:
    home = state.home(cfg)
    return {str(p.relative_to(home)): p.read_bytes() for p in sorted(home.rglob("*")) if p.is_file()}


# --- AC 1: the answer route ---

def test_wording_answer_goes_to_build_medium(tmp_path, monkeypatch, capsys):
    cfg, personas, r = asked(tmp_path, monkeypatch)
    old = SPEC.read_bytes()
    capsys.readouterr()
    code, out = answer(cfg, personas, tmp_path, WORDING, capsys)
    assert (code, out.out) == (0, "WB: ANSWER OK 7\n")
    st = state.load(cfg, "7")
    new = old + (b"" if old.endswith(b"\n") else b"\n") + b"\n## Answers to the spec check (step 1)\n\n" \
        + WORDING.encode("utf-8")
    item = state.item_dir(cfg, "7")
    assert st["spec"] == {"path": str(item / "specs" / f"{hashlib.sha256(new).hexdigest()[:16]}.md"),
                          "sha256": hashlib.sha256(new).hexdigest()}
    assert open(st["spec"]["path"], "rb").read() == new  # the old bytes, then the heading and the file
    assert SPEC.read_bytes() == old  # the owner's file stays
    assert (item / "answers" / "001.md").read_bytes() == WORDING.encode("utf-8")
    assert (item / "answers" / "001.diff").is_file()
    assert (st["stage"], st["status"], st["question"]) == ("build", "running", None)
    assert "spec_delta" not in st["records"]
    r.add("builder", READY).add("reviewer", "REVIEW: CLOSE").add("second-reviewer", CR_CLEAN)
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "ready" and r.roles() == ["spec-checker", "builder", "second-reviewer", "reviewer"]
    prompt = (item / "runs" / "002-builder" / "prompt.md").read_text(encoding="utf-8")
    assert f"- Reply of step 1 (spec-checker): {machine.reply_path(st['steps'][0])}\n" in prompt
    assert f"- Spec: {st['spec']['path']}\n" in prompt and f"- Owner answer: {item / 'answers' / '001.md'}\n" in prompt


def test_a_line_feed_is_added_to_a_spec_without_one(tmp_path, monkeypatch):
    cfg, personas, _ = asked(tmp_path, monkeypatch, GOOD_SPEC_TEXT.rstrip("\n"))
    assert answer(cfg, personas, tmp_path, WORDING)[0] == 0
    data = open(state.load(cfg, "7")["spec"]["path"], "rb").read()
    assert data.startswith(GOOD_SPEC_TEXT.rstrip("\n").encode("utf-8") + b"\n\n## Answers to the spec check (step 1)\n\n")


def test_wording_answer_goes_to_build_high(tmp_path, monkeypatch):
    cfg, personas, r = asked(tmp_path, monkeypatch, HIGH)
    st = state.load(cfg, "7")
    old = open(st["spec"]["path"], "rb").read()
    st["approvals"].append({"kind": "high", "spec_sha256": hashlib.sha256(old).hexdigest(),
                            "spec_bytes": len(old), "url": st["work"]["url"], "time": "t"})  # what wb approve records
    state.save(cfg, st)
    assert answer(cfg, personas, tmp_path, WORDING)[0] == 0
    st = state.load(cfg, "7")
    a = st["approvals"][0]
    assert len(a["kept"]) == 1 and "void" not in a and machine.high_approved(st)
    r.add("builder", "BUILD: BLOCKED - stop here")
    st = machine.run_next(cfg, personas, "7")
    assert r.roles() == ["spec-checker", "builder"] and st["question"]["case"] == 2


def test_wording_answer_with_no_high_approval_waits_at_case_3(tmp_path, monkeypatch):
    cfg, personas, r = asked(tmp_path, monkeypatch, HIGH)
    assert answer(cfg, personas, tmp_path, WORDING)[0] == 0
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["question"]["case"]) == ("build", 3) and r.roles() == ["spec-checker"]


# --- AC 2: a change runs 1 delta check ---

@pytest.mark.parametrize("wrapped", [False, True], ids=["plain", "wrapped"])
def test_change_runs_a_delta_check(tmp_path, monkeypatch, wrapped):
    cfg, personas, r = asked(tmp_path, monkeypatch)
    old = SPEC.read_bytes()
    assert answer(cfg, personas, tmp_path, "1. wording: a\n2. change: AC: AC 3 is new\n")[0] == 0
    st = state.load(cfg, "7")
    item = state.item_dir(cfg, "7")
    new = open(st["spec"]["path"], "rb").read()
    diff = item / "answers" / "001.diff"
    from_sha, to_sha = hashlib.sha256(old).hexdigest(), hashlib.sha256(new).hexdigest()
    assert diff.read_text(encoding="utf-8") == "".join(difflib.unified_diff(
        old.decode().splitlines(keepends=True), new.decode().splitlines(keepends=True),
        f"spec {from_sha[:16]}", f"spec {to_sha[:16]}"))
    assert diff.read_text(encoding="utf-8").startswith(f"--- spec {from_sha[:16]}\n+++ spec {to_sha[:16]}\n")
    assert (st["stage"], st["status"]) == ("spec-check", "running")
    assert st["records"]["spec_delta"] == {"step": 1, "diff": str(diff), "from_sha256": from_sha, "to_sha256": to_sha}
    asking = machine.reply_path(st["steps"][0])
    stage = (ROOT / "prompts" / "spec-delta.md").read_bytes()
    if wrapped:
        inputs = tmp_path / "inputs"
        inputs.mkdir()
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        data = machine.write_prompt(st, "spec-checker", run_dir, inputs).read_bytes()
        assert (inputs / "spec.diff").read_bytes() == diff.read_bytes()
        want = [f"- Reply of step 1 (spec-checker): {inputs / 'reply-001-spec-checker.txt'}",
                f"- Spec diff: {inputs / 'spec.diff'}", f"- Owner answer: {inputs / 'answer-001.md'}"]
    else:
        r.add("spec-checker", GO)
        machine.run_next(cfg, personas, "7")
        data = (item / "runs" / "002-spec-checker" / "prompt.md").read_bytes()
        want = [f"- Reply of step 1 (spec-checker): {asking}", f"- Spec diff: {diff}",
                f"- Owner answer: {item / 'answers' / '001.md'}"]
    assert data.endswith(stage) and not data.endswith((ROOT / "prompts" / "spec-check.md").read_bytes())
    lines = data[:-len(stage)].decode("utf-8").splitlines()
    assert [x for x in lines if x.startswith(("- Reply of", "- Spec diff", "- Owner answer"))] == want
    if not wrapped:  # GO of the delta check goes to build, and the key drops
        st = state.load(cfg, "7")
        assert st["stage"] == "build" and "spec_delta" not in st["records"]


def test_delta_questions_wait_with_wait_text(tmp_path, monkeypatch):
    cfg, personas, r = asked(tmp_path, monkeypatch)
    assert answer(cfg, personas, tmp_path, "1. change: scope: more\n2. change: live: a deploy\n")[0] == 0
    line = "SPEC-CHECK 7: QUESTIONS - 1 questions"
    r.add("spec-checker", line)
    st = machine.run_next(cfg, personas, "7")
    assert r.roles() == ["spec-checker", "spec-checker"]
    assert st["question"]["text"] == spec_answer.DEFAULTS["wait_text"].format(line=line)
    assert st["question"]["spec_questions"] and "spec_delta" not in st["records"]
    # the next answer takes the delta step as the asking step
    assert answer(cfg, personas, tmp_path, "1. wording: fine\n")[0] == 0
    assert state.load(cfg, "7")["stage"] == "build"
    assert b"## Answers to the spec check (step 2)\n\n1. wording: fine\n" in open(
        state.load(cfg, "7")["spec"]["path"], "rb").read()


def test_a_new_intake_drops_the_delta(tmp_path, monkeypatch):
    cfg, personas, _ = asked(tmp_path, monkeypatch)
    assert answer(cfg, personas, tmp_path, "1. change: tier: High\n2. wording: b\n")[0] == 0
    st = state.load(cfg, "7")
    assert "spec_delta" in st["records"] and st["tier"] == "Medium"  # change: tier changes no stored tier
    st.update(status="waiting", question={"case": 2, "text": "q", "run_folder": None, "since": "t"})
    state.save(cfg, st)
    from wb import intake
    assert intake.intake(cfg, str(SPEC), "7") == []
    assert "spec_delta" not in state.load(cfg, "7")["records"]


# --- AC 3: refusals write nothing ---

def _no_count_other_step(cfg):
    st = state.load(cfg, "7")
    st["question"]["run_folder"] = "/another/run"
    state.save(cfg, st)


def _no_count_line(cfg):
    st = state.load(cfg, "7")
    st["steps"][-1]["last_line"] = "SPEC-CHECK 7: QUESTIONS - some questions"
    state.save(cfg, st)


def _no_count_zero(cfg):
    st = state.load(cfg, "7")
    st["steps"][-1]["last_line"] = "SPEC-CHECK 7: QUESTIONS - 0 questions"
    state.save(cfg, st)


def _spec_edited(cfg):
    st = state.load(cfg, "7")
    st["spec"]["sha256"] = "0" * 64
    state.save(cfg, st)


def _spec_missing(cfg):
    st = state.load(cfg, "7")
    st["spec"]["path"] = str(state.home(cfg) / "gone.md")
    state.save(cfg, st)


NO_COUNT = spec_answer.DEFAULTS["no_count"]
CHANGED = "the spec changed since intake: run wb intake again"
BAD = spec_answer.DEFAULTS["bad_file"].format(n=2)


@pytest.mark.parametrize("prepare, text, reason", [
    (None, "1. wording: a\n", BAD),
    (None, "1. wording: a\n2. wording: b\n3. wording: c\n", BAD),
    (None, "1. wording: a\n1. wording: b\n2. wording: c\n", BAD),
    (None, "1. wording: a\n2. change: colour: b\n", BAD),
    (None, "1. wording: a\n2. wording:\n", BAD),
    (None, "1. wording: a\nnote\n2. wording: b\n", BAD),
    (None, b"1. wording: \xff\n2. wording: b\n", BAD),
    (_no_count_other_step, WORDING, NO_COUNT),
    (_no_count_line, WORDING, NO_COUNT),
    (_no_count_zero, WORDING, NO_COUNT),
    (_spec_edited, WORDING, CHANGED),
    (_spec_missing, WORDING, CHANGED),
    (None, "1. wording: TODO\n2. wording: b\n", spec_answer.DEFAULTS["check_failed"].format(
        problems=f"line {GOOD_SPEC_TEXT.count(chr(10)) + 4}: an open-question mark: TODO")),
], ids=["short", "long", "twice", "kind", "empty", "free", "utf8", "other_step", "no_line", "zero", "spec_changed",
        "spec_missing", "check_failed"])
def test_refusals_write_nothing(tmp_path, monkeypatch, capsys, prepare, text, reason):
    cfg, personas, _ = asked(tmp_path, monkeypatch)
    if prepare:
        prepare(cfg)
    before = snapshot(cfg)
    capsys.readouterr()
    code, out = answer(cfg, personas, tmp_path, text, capsys)
    assert (code, out.out) == (1, f"WB: ANSWER REFUSE 7 - {reason}\n")
    assert snapshot(cfg) == before


def test_check_failed_by_size(tmp_path, monkeypatch, capsys):
    cfg, personas, _ = asked(tmp_path, monkeypatch)
    cfg["specs"]["max_kb"] = 1
    before = snapshot(cfg)
    code, out = answer(cfg, personas, tmp_path, "1. wording: " + "x" * 1024 + "\n2. wording: b\n", capsys)
    assert code == 1 and "the answered spec fails the intake check: the spec is " in out.out
    assert snapshot(cfg) == before


def test_unreadable_answer_is_exit_2(tmp_path, monkeypatch, capsys):
    cfg, personas, _ = asked(tmp_path, monkeypatch)
    before = snapshot(cfg)
    missing = tmp_path / "missing.md"
    capsys.readouterr()
    assert main(["answer", "7", "--file", str(missing)], cfg=cfg, personas=personas) == 2
    assert f"wb: cannot read the answer {missing}: " in capsys.readouterr().err
    assert snapshot(cfg) == before


# --- AC 4: the events ---

def test_spec_answer_events(tmp_path, monkeypatch):
    cfg, personas, r = asked(tmp_path, monkeypatch)
    old_sha = state.load(cfg, "7")["spec"]["sha256"]
    n = len(event_lines(cfg))
    assert answer(cfg, personas, tmp_path, "1. change: live: a deploy\n2. change: AC: x\n")[0] == 0
    new = event_lines(cfg)[n:]
    assert [e["kind"] for e in new] == ["answer", "wait_end", "spec_answer"]
    assert new[0]["by"] == "owner" and new[1]["how"] == "answer"
    assert {k: v for k, v in new[2].items() if k not in ("v", "time")} == {
        "kind": "spec_answer", "item": "7", "by": "owner", "points": 2, "changes": ["AC", "live"],
        "route": "delta", "from_sha256": old_sha, "to_sha256": state.load(cfg, "7")["spec"]["sha256"]}
    assert "spec_answer" in notify.QUIET_KINDS


def test_spec_answer_event_of_wording_only(tmp_path, monkeypatch):
    cfg, personas, _ = asked(tmp_path, monkeypatch)
    assert answer(cfg, personas, tmp_path, WORDING)[0] == 0
    ev = event_lines(cfg)[-1]
    assert (ev["kind"], ev["changes"], ev["route"], ev["points"]) == ("spec_answer", [], "build", 2)


# --- AC 5: the texts in config ---

def test_spec_answer_texts_defaults():
    assert spec_answer.texts({}) == {
        "wait_text": "The spec check asks questions ({line}). Answer with wb answer, or amend the spec and run"
                     " wb intake again.",
        "heading": "## Answers to the spec check (step {step})",
        "bad_file": "the answer needs 1 line for each of the {n} points: <k>. wording: <text> or"
                    " <k>. change: <AC|scope|tier|live>: <text>",
        "no_count": "the last spec check did not ask these questions: run wb intake again",
        "check_failed": "the answered spec fails the intake check: {problems}",
    }


def test_spec_answer_texts_override(tmp_path, monkeypatch, capsys):
    cfg, personas, _ = asked(tmp_path, monkeypatch)
    cfg["spec_answer"] = {"heading": "## Owner answers {step}", "bad_file": "need {n} lines"}
    assert answer(cfg, personas, tmp_path, "1. wording: a\n", capsys)[1].out == "WB: ANSWER REFUSE 7 - need 2 lines\n"
    assert answer(cfg, personas, tmp_path, WORDING)[0] == 0
    assert b"\n## Owner answers 1\n\n1. wording:" in open(state.load(cfg, "7")["spec"]["path"], "rb").read()


BAD_VALUES = [("wait_text", "two\nlines {line}"), ("wait_text", "no placeholder"), ("heading", "# Answers {step}"),
              ("heading", "## Answers"), ("bad_file", 3), ("bad_file", "{n} and {x}"), ("no_count", "{n}"),
              ("check_failed", "{problems"), ("wait_text", "{line:{x}}"), ("wait_text", "{line!z}"), ("check_failed", ""), ("heading", "## A {step}\r")]


@pytest.mark.parametrize("key, value", BAD_VALUES)
def test_a_bad_text_is_a_usage_error_at_answer_and_run_next(tmp_path, monkeypatch, capsys, key, value):
    cfg, personas, _ = asked(tmp_path, monkeypatch)
    cfg["spec_answer"] = {key: value}
    before = snapshot(cfg)
    capsys.readouterr()
    code, out = answer(cfg, personas, tmp_path, WORDING, capsys)
    assert code == 2 and out.err == (f"wb: the config key spec_answer.{key} must be 1 line of text:"
                                     " see config/workbench.example.toml\n")
    with pytest.raises(spec_answer.UsageError, match=rf"spec_answer\.{key} must be 1 line"):
        machine.run_next(cfg, personas, "7")
    assert snapshot(cfg) == before



def test_a_bad_text_is_a_usage_error_at_any_answer(tmp_path, monkeypatch, capsys):
    cfg, personas, _ = start(tmp_path, monkeypatch)  # running: no wait to answer
    cfg["spec_answer"] = {"heading": "## Answers"}
    code, out = answer(cfg, personas, tmp_path, WORDING, capsys)
    assert code == 2 and "spec_answer.heading must be 1 line" in out.err


# --- AC 6: the docs ---

def test_spec_answer_docs():
    stages = (ROOT / "process" / "stages.md").read_text(encoding="utf-8").splitlines()
    assert stages[64].endswith(
        "The owner answers with `wb answer` and approves with `wb approve` at a terminal. Answers to a spec check go"
        " into the spec with no new full check. A new check runs only for a change of an AC, the scope, the tier or"
        " a live step, and it gets the earlier report, the answers and the diff of the spec as input. A rewrite of"
        " the spec is a new `wb intake`.")
    specs = (ROOT / "docs" / "specs.md").read_text(encoding="utf-8").splitlines()
    assert specs[60] == ("- For a High tier item, the main session writes the answers to the spec check in a last"
                         " `## Answers to the spec check` section, after the approved text, so that the owner's high"
                         " approval of the spec stays valid at the new intake. With `wb answer` at a spec-check stop,"
                         " `wb` appends that section itself, and the approval stays valid with no new intake.")
    readme = (ROOT / "wb" / "README.md").read_text(encoding="utf-8").splitlines()
    rows = {n: next(x for x in readme if x.startswith(f"| `{n}` |")) for n in ("answer", "notify")}
    for part in ("`spec_questions`", "`<k>. wording: <text>`", "`<k>. change: <AC|scope|tier|live>: <text>`",
                 "`<item>/specs/<sha16>.md`", "`answers/NNN.diff`", "`records.spec_delta`", "`prompts/spec-delta.md`",
                 "`spec_answer`", "`kept`", "`[spec_answer]`"):
        assert part in rows["answer"], part
    quiet = rows["notify"].split("**FYI**", 1)[1].split("which `notify` skips", 1)[0]
    assert "`spec_answer`" in quiet
    for field in ("spec_answer (by, points, changes, route, from_sha256, to_sha256)", "wb answer"):
        assert field in events.__doc__, field
    example = (ROOT / "config" / "workbench.example.toml").read_text(encoding="utf-8")
    assert "\n# [spec_answer]\n" in example
    for key, value in spec_answer.DEFAULTS.items():
        assert f"\n# {key} = {json.dumps(value)}\n" in example, key


# --- rework: the findings of the reviews ---

@pytest.mark.parametrize("argv", [["run-next", "7"], ["run-next", "7", "--foreground"]], ids=["detached", "foreground"])
def test_a_bad_text_is_a_usage_error_at_the_run_next_cli(tmp_path, monkeypatch, capsys, argv):
    from wb import run
    cfg, personas, r = start(tmp_path, monkeypatch)  # running: the detached mode would start a child
    spawned = []
    monkeypatch.setattr(run, "spawn", lambda a, log: spawned.append(a))
    cfg["spec_answer"] = {"heading": "## Answers"}
    before = snapshot(cfg)
    capsys.readouterr()
    assert main(argv, cfg=cfg, personas=personas) == 2
    out = capsys.readouterr()
    assert out.out == "" and out.err == ("wb: the config key spec_answer.heading must be 1 line of text:"
                                         " see config/workbench.example.toml\n")
    assert spawned == [] and r.roles() == [] and snapshot(cfg) == before


@pytest.mark.parametrize("key, value", [("heading", "## Answer {step:s}"), ("bad_file", "need {n:s} lines")])
def test_a_text_that_does_not_format_with_its_runtime_types_is_refused(key, value):
    with pytest.raises(spec_answer.UsageError, match=rf"spec_answer\.{key} must be 1 line"):
        spec_answer.texts({"spec_answer": {key: value}})


@pytest.mark.parametrize("text", ["1. wording: a\n" + "9" * 5000 + ". wording: b\n",
                                  "1. wording: a\n10000000000. wording: b\n"], ids=["digits", "large"])
def test_an_oversized_point_number_is_a_bad_file(tmp_path, monkeypatch, capsys, text):
    cfg, personas, _ = asked(tmp_path, monkeypatch)
    before = snapshot(cfg)
    capsys.readouterr()
    code, out = answer(cfg, personas, tmp_path, text, capsys)
    assert (code, out.out) == (1, f"WB: ANSWER REFUSE 7 - {BAD}\n")
    assert snapshot(cfg) == before


def test_a_large_count_is_not_built_as_a_range(monkeypatch):
    import builtins
    real = builtins.range
    monkeypatch.setattr(builtins, "range", lambda *a: real(*a) if a[-1] <= 10 ** 6 else pytest.fail(f"range{a}"))
    assert spec_answer.parse(b"1. wording: a\n", 10 ** 12) is None


def test_an_oversized_count_is_no_count(tmp_path, monkeypatch, capsys):
    cfg, personas, _ = asked(tmp_path, monkeypatch)
    st = state.load(cfg, "7")
    st["steps"][-1]["last_line"] = "SPEC-CHECK 7: QUESTIONS - " + "9" * 5000 + " questions"
    state.save(cfg, st)
    before = snapshot(cfg)
    capsys.readouterr()
    code, out = answer(cfg, personas, tmp_path, WORDING, capsys)
    assert (code, out.out) == (1, f"WB: ANSWER REFUSE 7 - {NO_COUNT}\n")
    assert snapshot(cfg) == before


def test_the_diff_of_a_spec_without_a_final_line_feed_marks_it(tmp_path, monkeypatch):
    text = GOOD_SPEC_TEXT.rstrip("\n")
    cfg, personas, _ = asked(tmp_path, monkeypatch, text)
    assert answer(cfg, personas, tmp_path, "1. wording: a\n2. change: AC: AC 3 is new")[0] == 0
    diff = (state.item_dir(cfg, "7") / "answers" / "001.diff").read_text(encoding="utf-8")
    last = text.splitlines()[-1]
    marker = "\\ No newline at end of file\n"
    assert f"\n-{last}\n{marker}+{last}\n" in diff  # the old last line and its copy are 2 physical lines
    assert diff.endswith(f"\n+2. change: AC: AC 3 is new\n{marker}")
    assert diff.endswith("\n") and all(x[:1] in " -+@\\" for x in diff.splitlines())
