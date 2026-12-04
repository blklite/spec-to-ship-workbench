"""graded findings, verified by the reviewer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from wb import machine, state
from wb_fakes import GOOD_SPEC_TEXT, HEAD, start


@pytest.fixture
def item(tmp_path, monkeypatch):
    return start(tmp_path, monkeypatch)


def run(item):
    cfg, personas, _ = item
    return machine.run_next(cfg, personas, "7")


def events_of(cfg) -> list[dict]:
    return [json.loads(x) for x in (state.home(cfg) / "events.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def unreadable(monkeypatch):
    """The reviewer step leaves no reply.txt and no stdout.txt."""
    real = machine.run_step

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        c = real(folder, prompt, timeout, runner, out, cfg=cfg)
        for name in ("reply.txt", "stdout.txt") if runner == "fake-reviewer" else ():
            (out / name).unlink()
        return c

    monkeypatch.setattr(machine, "run_step", step)


def codex_stream(folder: Path, text: str) -> None:
    """The run folder of an older codex step (before reply.txt): its JSON event stream in stdout.txt, no reply.txt."""
    evs = [{"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"},
           {"type": "item.completed", "item": {"id": "i0", "type": "agent_message", "text": "I read the diff."}},
           {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": text}},
           {"type": "turn.completed", "usage": {"input_tokens": 9, "cached_input_tokens": 0, "output_tokens": 3}}]
    (folder / "reply.txt").unlink(missing_ok=True)
    (folder / "stdout.txt").write_text("".join(json.dumps(e) + "\n" for e in evs), encoding="utf-8")
    (folder / "counters.json").write_text(json.dumps({"adapter": "codex", "model": "gpt-x"}), encoding="utf-8")


@pytest.fixture
def as_codex(monkeypatch):
    """Each review step leaves its reply as a codex step does: a JSON event stream in stdout.txt."""
    real = machine.run_step

    def step(folder, prompt, timeout, runner, out, *, cfg=None):
        c = real(folder, prompt, timeout, runner, out, cfg=cfg)
        if runner in ("fake-reviewer", "fake-second-reviewer") and (out / "reply.txt").is_file():
            codex_stream(out, (out / "reply.txt").read_text(encoding="utf-8"))
        return c

    monkeypatch.setattr(machine, "run_step", step)


# --- the owner's answer to the spec check: the fake adapter writes reply.txt ---


def test_a_fake_step_writes_its_final_text_to_reply_txt(item):
    _, _, r = item
    r.add("spec-checker", "Notes.\n\nSPEC-CHECK 7: QUESTIONS - 1 questions")
    st = run(item)
    reply = Path(st["steps"][0]["run_folder"]) / "reply.txt"
    assert reply.read_text(encoding="utf-8") == "Notes.\n\nSPEC-CHECK 7: QUESTIONS - 1 questions"
    assert machine.reply_path(st["steps"][0]) == str(reply)


# --- AC 1: the scale ---

PROMPTS = Path(machine.ROOT) / "prompts"
SCALE = ("For each finding, state the probability in this installation: Certain (it occurred), Likely (a normal"
         " input or a normal day reaches it), Unlikely (it needs a rare input or timing), Contrived (it needs a state"
         " that this installation does not produce). Critical and High need Certain or Likely. Grade an Unlikely"
         " finding as Medium at most, and a Contrived finding as Low.")
FACTS = ("1 owner runs this installation.", "1 family uses its apps.",
         "Each host has 1 agent user and no other local user.", "No app has public users.",
         "Grade by this installation, not by the worst case anywhere.")


def section(text: str, heading: str) -> str:
    start = text.index(f"\n{heading}\n")
    end = text.find("\n## ", start + 1)
    return text[start:end if end >= 0 else len(text)]


def test_both_prompts_hold_the_same_probability_section():
    review, code = ((PROMPTS / n).read_text(encoding="utf-8") for n in ("review.md", "code-review.md"))
    part = section(review, "## Probability in this installation")
    assert part == section(code, "## Probability in this installation")
    lines = part.strip().splitlines()
    assert SCALE in lines
    assert [x.removeprefix("- ") for x in lines if x.startswith("- ")] == list(FACTS)


def test_the_head_lines_carry_the_grade():
    review, code = ((PROMPTS / n).read_text(encoding="utf-8") for n in ("review.md", "code-review.md"))
    assert "\n[<Severity>] <Grade> <path>:<line> - <the defect, in 1 or 2 sentences>\n" in code
    assert "\n   [<Severity>] <Grade> <path>:<line> - <the defect> (blocking | not blocking)\n" in review
    assert ("Only a Critical or High finding, your own or a verified one of the second review, graded Certain or"
            " Likely, blocks. A verified Medium finding goes to the follow-up list.") in section(
        review, "## Blocking findings")


# --- AC 2: the order ---

GO = "SPEC-CHECK 7: GO"
READY = "BUILD: READY " + HEAD
CLOSE = "No finding blocks.\n\nREVIEW: CLOSE"
CR_CLEAN = "No findings.\n\nCODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"


def happy(r):
    for role, text in (("spec-checker", GO), ("builder", READY), ("reviewer", CLOSE), ("second-reviewer", CR_CLEAN)):
        if not r.queues[role]:
            r.add(role, text)
    return r


def test_a_low_item_with_no_second_review_runs_the_reviewer(tmp_path, monkeypatch):
    low = GOOD_SPEC_TEXT.replace("**Tier:** Medium", "**Tier:** Low")
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=low)
    happy(r)
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "ready" and r.roles() == ["spec-checker", "builder", "reviewer"]
    assert machine.roles_of({**st, "stage": "review"}, cfg) == ("reviewer",)


# --- AC 3: the input ---

HIGH_REWORK = "[High] Certain a.py:1 - a wrong field (blocking)\nFix: the right field.\n\nREVIEW: REWORK - 1 blocking"


def reply_lines(st: dict, n: int) -> list[str]:
    prompt = (Path(st["steps"][n - 1]["run_folder"]) / "prompt.md").read_text(encoding="utf-8")
    return [x for x in prompt.splitlines() if x.startswith("- Reply of step ")]


def test_the_second_review_runs_first_and_the_reviewer_gets_its_reply(item):
    _, _, r = item
    st = run(item[:2] + (happy(r),))
    assert st["status"] == "ready" and r.roles() == ["spec-checker", "builder", "second-reviewer", "reviewer"]
    second = st["steps"][2]
    assert second["role"] == "second-reviewer"
    assert reply_lines(st, 4) == [f"- Reply of step 2 (builder): {machine.reply_path(st['steps'][1])}",
                                  f"- Reply of step 3 (second-reviewer): {machine.reply_path(second)}"]
    assert machine.reply_path(second).endswith("reply.txt")
    assert reply_lines(st, 3) == [f"- Reply of step 2 (builder): {machine.reply_path(st['steps'][1])}"]


def test_an_unavailable_second_review_goes_on_to_the_reviewer_and_is_no_input(item):
    cfg, _, r = item
    cfg["runners"]["fake-second-reviewer"]["command"] = "no-such-cli-for-the-workbench"
    st = run(item[:2] + (happy(r),))
    assert st["status"] == "ready" and r.roles() == ["spec-checker", "builder", "second-reviewer", "reviewer"]
    assert [s["status"] for s in st["steps"][2:]] == ["UNAVAILABLE", "OK"]
    assert [x.split(" (")[1] for x in reply_lines(st, 4)] == ["builder): " + machine.reply_path(st["steps"][1])]


def test_after_a_rework_the_reviewer_gets_the_second_review_of_its_round(item):
    _, _, r = item
    happy(r.add("reviewer", HIGH_REWORK, CLOSE).add("rework", "REWORK: DONE"))
    st = run(item)
    assert st["status"] == "ready", st["question"]
    roles = [s["role"] for s in st["steps"]]
    assert roles == ["spec-checker", "builder", "second-reviewer", "reviewer", "rework", "second-reviewer", "reviewer"]
    assert [x.split(":")[0] for x in reply_lines(st, 7)] == ["- Reply of step 2 (builder)",
                                                             "- Reply of step 5 (rework)",
                                                             "- Reply of step 6 (second-reviewer)"]


def test_a_second_review_of_an_earlier_round_is_no_input():
    def step(n, role, stage, verdict=None):
        return {"n": n, "role": role, "stage": stage, "run_folder": f"/r/{n}",
                "outcome": {"verdict": verdict} if verdict else None}
    st = {"records": {}, "steps": [step(1, "spec-checker", "spec-check", "GO"), step(2, "builder", "build", "READY"),
                                   step(3, "second-reviewer", "review", "CODE-REVIEW"),
                                   step(4, "reviewer", "review", "REWORK"), step(5, "rework", "rework", "DONE"),
                                   step(6, "second-reviewer", "review")]}  # round 2: UNAVAILABLE
    assert machine.second_review(st) is None
    assert [s["n"] for s in machine.inputs(st, "reviewer")] == [2, 5]
    st["steps"][-1]["outcome"] = {"verdict": "CODE-REVIEW"}
    assert [s["n"] for s in machine.inputs(st, "reviewer")] == [2, 5, 6]


def test_a_wrapped_reviewer_step_gets_a_copy_of_the_second_review(item, tmp_path):
    cfg, _, r = item
    st = run(item[:2] + (happy(r),))
    inputs, out = tmp_path / "inputs", tmp_path / "run"
    inputs.mkdir(), out.mkdir()
    prompt = machine.write_prompt(st, "reviewer", out, inputs).read_text(encoding="utf-8")
    copy = inputs / "reply-003-second-reviewer.txt"
    assert f"\n- Reply of step 3 (second-reviewer): {copy}\n" in prompt
    assert copy.read_bytes() == Path(machine.reply_path(st["steps"][2])).read_bytes()


# --- AC 7: the texts in config ---


def test_the_grade_texts_have_code_defaults_that_the_example_config_shows():
    assert machine.grade_texts({}) == {
        "no_second_line": "No grade line for the {total} second-review findings (step {step}).",
        "ungraded": "{count} Critical, High or blocking findings lack a grade.",
        "bad_grade": "{count} Critical, High or blocking findings are Unlikely or Contrived.",
        "count_mismatch": "The reviewer says {said} blocking; {count} lines qualify.",
        "count_off": "{total} second-review findings; {sum} counted, {lines} verify lines.",
    }
    text = (Path(machine.ROOT) / "config" / "workbench.example.toml").read_text(encoding="utf-8")
    block = text[text.index("# [review_grade]\n"):]
    for key, value in machine.GRADE_TEXTS.items():
        assert f"\n# {key} = {json.dumps(value)}\n" in block


def snapshot(cfg) -> dict:
    home = state.home(cfg)
    return {str(p.relative_to(home)): p.read_bytes() for p in sorted(home.rglob("*")) if p.is_file()}


BAD_TEXTS = [(None, "a table of another type"), ("no_second_line", "two\nlines {total} {step}"),
             ("no_second_line", "{total} only"), ("ungraded", "no placeholder"), ("bad_grade", 3),
             ("count_mismatch", "{said} {count} {x}"), ("count_off", "{total} {sum}"), ("count_off", ""),
             ("ungraded", "{count}\r"), ("ungraded", "{count"),
             # a format that the int of the wait does not take: it would raise at the wait, after the writes
             ("ungraded", "{count:s} lack a grade."), ("count_off", "{total:s} found; {sum} counted, {lines} lines.")]


@pytest.mark.parametrize("key, value", BAD_TEXTS)
def test_a_bad_grade_text_is_a_usage_error_at_the_start_of_run_next(item, capsys, key, value):
    from wb.cli import main
    cfg, personas, _ = item
    cfg["review_grade"] = {key: value} if key else value
    before = snapshot(cfg)
    with pytest.raises(machine.UsageError) as e:
        machine.run_next(cfg, personas, "7")
    assert str(e.value) == (f"the config key review_grade.{key or 'no_second_line'} must be 1 line of text:"
                            " see config/workbench.example.toml")
    assert snapshot(cfg) == before
    capsys.readouterr()
    assert main(["run-next", "7", "--foreground"], cfg=cfg, personas=personas) == 2
    assert capsys.readouterr().err == f"wb: {e.value}\n"
    assert state.load(cfg, "7")["steps"] == []


# --- AC 4: the verify lines ---

CR_TWO = ("[Medium] Likely a.py:3 - a slow loop\nFix: 1 batch.\n[Low] Contrived b.py:9 - dead code\nFix: drop it.\n\n"
          "CODE-REVIEW: 2 findings (0 critical, 0 high, 1 medium, 1 low)")
VERIFY = ("1. Likely [Medium] a.py:3 - the loop calls the API once per row\n"
          "2. Not verified [Low] b.py:9 - the file has 4 lines\n")
SECOND_OK = "SECOND-REVIEW: 2 findings (0 certain, 1 likely, 0 unlikely, 0 contrived, 1 not verified)"


def reviewed(item, reply: str, second: str = CR_TWO):
    cfg, personas, r = item
    happy(r.add("second-reviewer", second).add("reviewer", reply))
    return machine.run_next(cfg, personas, "7")


def test_an_int_format_of_a_grade_text_is_good_and_is_used(item):
    item[0]["review_grade"] = {"no_second_line": "{total:d} second-review findings, step {step:03d}, no grade line."}
    st = reviewed(item, f"{VERIFY}\nREVIEW: CLOSE")
    assert st["question"]["text"] == "2 second-review findings, step 003, no grade line."


def test_verify_lines_and_a_second_review_line_that_add_up_pass(item):
    head = "[Medium] Likely a.py:3 - a slow loop (not blocking)"
    st = reviewed(item, f"{VERIFY}\n{head}\n\n{SECOND_OK}\n\nREVIEW: CLOSE")
    assert st["status"] == "ready"


def test_no_second_review_line_waits_with_no_retry(item):
    st = reviewed(item, f"{VERIFY}\nREVIEW: CLOSE")
    assert (st["status"], st["stage"], st["question"]["case"]) == ("waiting", "review", 2)
    assert st["question"]["text"] == "No grade line for the 2 second-review findings (step 3)."
    assert item[2].roles() == ["spec-checker", "builder", "second-reviewer", "reviewer"]
    assert "reviewer" not in st["review_pass"]


@pytest.mark.parametrize("last_good", [False, True])
def test_the_last_second_review_line_wins(item, last_good):
    bad = SECOND_OK.replace("1 likely", "2 likely")
    lines = [bad, SECOND_OK] if last_good else [SECOND_OK, bad]
    st = reviewed(item, f"{VERIFY}{lines[0]}\n{lines[1]}\n\nREVIEW: CLOSE")
    assert (st["question"] or {}).get("text") == (None if last_good else
                                                  "2 second-review findings; 3 counted, 2 verify lines.")


@pytest.mark.parametrize("reply, text", [
    (f"{VERIFY}{SECOND_OK.replace('1 not verified', '0 not verified')}\nREVIEW: CLOSE",
     "2 second-review findings; 1 counted, 2 verify lines."),
    (f"{VERIFY}{SECOND_OK.replace('2 findings', '3 findings')}\nREVIEW: CLOSE",
     "2 second-review findings; 2 counted, 2 verify lines."),
    (f"{VERIFY.splitlines()[0]}\n{SECOND_OK}\nREVIEW: CLOSE", "2 second-review findings; 2 counted, 1 verify lines."),
    (f"{VERIFY}3. Certain [High] c.py:1 - one more\n{SECOND_OK}\nREVIEW: CLOSE",
     "2 second-review findings; 2 counted, 3 verify lines."),
    (f"{VERIFY.replace('a.py:3 - ', 'a.py:3 ')}{SECOND_OK}\nREVIEW: CLOSE",
     "2 second-review findings; 2 counted, 1 verify lines."),
])
def test_counts_off_wait(item, reply, text):
    st = reviewed(item, reply)
    assert (st["status"], st["question"]["case"], st["question"]["text"]) == ("waiting", 2, text)


def test_an_unreadable_reply_with_second_review_findings_waits(item, unreadable):
    st = reviewed(item, f"{VERIFY}{SECOND_OK}\nREVIEW: CLOSE")
    assert st["question"]["text"] == "No grade line for the 2 second-review findings (step 3)."


def test_after_the_answer_the_reviewer_runs_again_on_the_same_second_review(item, tmp_path):
    cfg, personas, r = item
    st = reviewed(item, f"{VERIFY}\nREVIEW: CLOSE")
    assert st["status"] == "waiting"
    answer = tmp_path / "a.md"
    answer.write_text("Add the line.\n", encoding="utf-8")
    assert machine.answer(cfg, "7", str(answer)) is None
    r.add("reviewer", f"{VERIFY}{SECOND_OK}\nREVIEW: CLOSE")
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "ready"
    assert r.roles()[2:] == ["second-reviewer", "reviewer", "reviewer"]
    assert reply_lines(st, 5)[-1].startswith("- Reply of step 3 (second-reviewer): ")


def test_the_config_text_of_a_wait_is_used(item):
    item[0]["review_grade"] = {"no_second_line": "Missing: {total} at {step}."}
    assert reviewed(item, "REVIEW: CLOSE")["question"]["text"] == "Missing: 2 at 3."


def test_the_review_prompt_asks_for_the_verify_lines_and_the_second_review_line():
    text = (PROMPTS / "review.md").read_text(encoding="utf-8")
    verify = ("```\n<k>. <Certain | Likely | Unlikely | Contrived | Not verified> [<Severity>] <path>:<line>"
              " - <what you read at the cite>\n```")
    line = ("```\nSECOND-REVIEW: <t> findings (<c> certain, <l> likely, <u> unlikely, <x> contrived,"
            " <v> not verified)\n```")
    assert 0 <= text.index(verify) < text.index(line) < text.index("The last line of your reply is exactly")
    assert "with your severity and your grade" in text
    assert machine.SECOND_LINE.fullmatch(SECOND_OK) and machine.VERIFY_LINE.fullmatch(VERIFY.splitlines()[0])


# --- AC 5: the block rule in code ---

CR_HIGH = ("[High] Certain a.py:1 - a wrong field\nFix: x.\n\n"
           "CODE-REVIEW: 1 findings (0 critical, 1 high, 0 medium, 0 low)")
SECOND_ONE = "SECOND-REVIEW: 1 findings (0 certain, 0 likely, {u} unlikely, 0 contrived, {v} not verified)"


def test_a_second_review_high_and_close_is_ready(item):
    """The reviewer verified the High as Unlikely and graded it Medium: no round."""
    reply = ("1. Unlikely [High] a.py:1 - the field is right on each normal input\n"
             "[Medium] Unlikely a.py:1 - a wrong field on a rare input (not blocking)\n"
             f"{SECOND_ONE.format(u=1, v=0)}\nREVIEW: CLOSE")
    st = reviewed(item, reply, CR_HIGH)
    assert st["status"] == "ready" and st["rounds_used"] == 0
    assert item[2].roles() == ["spec-checker", "builder", "second-reviewer", "reviewer"]


def test_a_verified_high_that_blocks_starts_a_round_with_cause_reviewer(item):
    cfg = item[0]
    reply = ("1. Certain [High] a.py:1 - the field is wrong\n"
             "[High] Certain a.py:1 - a wrong field (blocking)\n"
             "SECOND-REVIEW: 1 findings (1 certain, 0 likely, 0 unlikely, 0 contrived, 0 not verified)\n"
             "REVIEW: REWORK - 1 blocking")
    item[2].add("rework", "REWORK: BLOCKED - stop here")
    st = reviewed(item, reply, CR_HIGH)
    assert (st["stage"], st["question"]["text"]) == ("rework", "The rework stopped: REWORK: BLOCKED - stop here")
    assert [(e["by"], e["cause"]) for e in events_of(cfg) if e["kind"] == "rework"] == [("auto", "reviewer")]


@pytest.mark.parametrize("heads, text", [
    ("[High] a.py:1 - x (not blocking)", "1 Critical, High or blocking findings lack a grade."),
    ("[Critical] Not verified a.py:1 - x (not blocking)\n[Medium] b.py:2 - y (blocking)",
     "2 Critical, High or blocking findings lack a grade."),
    ("[High] Unlikely a.py:1 - x (blocking)\n[Low] Contrived b.py:2 - y (blocking)\n[Medium] Unlikely c.py:3 - z",
     "2 Critical, High or blocking findings are Unlikely or Contrived."),
    ("[High] Unlikely a.py:1 - x (blocking)\n[High] a.py:2 - y (blocking)",  # ungraded comes first
     "1 Critical, High or blocking findings lack a grade."),
])
def test_ungraded_and_bad_grade_wait(item, heads, text):
    st = reviewed(item, f"{heads}\n\nREVIEW: CLOSE", CR_CLEAN)
    assert (st["status"], st["question"]["case"], st["question"]["text"]) == ("waiting", 2, text)
    assert "reviewer" not in st["review_pass"] and item[2].roles()[-1] == "reviewer"


@pytest.mark.parametrize("heads, last, text", [
    ("[High] Likely a.py:1 - x (blocking)", "REVIEW: REWORK - 2 blocking",
     "The reviewer says 2 blocking; 1 lines qualify."),
    ("[High] Likely a.py:1 - x (blocking)", "REVIEW: CLOSE", "The reviewer says 0 blocking; 1 lines qualify."),
    ("[Medium] Certain a.py:1 - x (blocking)", "REVIEW: REWORK - 1 blocking",
     "The reviewer says 1 blocking; 0 lines qualify."),
    ("[Critical] Certain a.py:1 - x (not blocking)", "REVIEW: REWORK - 1 blocking",
     "The reviewer says 1 blocking; 0 lines qualify."),
])
def test_a_count_mismatch_waits(item, heads, last, text):
    st = reviewed(item, f"{heads}\n\n{last}", CR_CLEAN)
    assert (st["status"], st["question"]["case"], st["question"]["text"]) == ("waiting", 2, text)


def test_c_blocking_lines_start_a_round_and_others_do_not_count(item):
    heads = ("[Critical] Certain a.py:1 - x (blocking)\n[High] Likely b.py:2 - y (blocking)\n"
             "[High] Likely c.py:3 - out of scope (not blocking)\n[Medium] Unlikely d.py:4 - z (not blocking)\n"
             "[Low] Contrived e.py:5 - w\n")
    item[2].add("rework", "REWORK: BLOCKED - stop here")
    st = reviewed(item, f"{heads}\nREVIEW: REWORK - 2 blocking", CR_CLEAN)
    assert st["stage"] == "rework" and st["steps"][-1]["role"] == "rework"


@pytest.mark.parametrize("last, stage", [("REVIEW: CLOSE", "delivery"), ("REVIEW: REWORK - 1 blocking", "review")])
def test_an_unreadable_reply_with_no_second_review_findings_counts_0(item, unreadable, last, stage):
    st = reviewed(item, f"[High] a.py:1 - x (blocking)\n\n{last}", CR_CLEAN)
    assert st["stage"] == stage
    if stage == "review":
        assert st["question"]["text"] == "The reviewer says 1 blocking; 0 lines qualify."


@pytest.mark.parametrize("reply, text", [
    ("[High] a.py:1 - x (blocking)\n\nREVIEW: CLOSE", "No grade line for the 1 second-review findings (step 3)."),
    (f"[High] a.py:1 - x (blocking)\n{SECOND_ONE.format(u=1, v=0)}\n\nREVIEW: CLOSE",
     "1 second-review findings; 1 counted, 0 verify lines."),
    # an ungraded second-review finding: ungraded only
    ("1. Not verified [High] a.py:1 - the file was not readable\n[High] Not verified a.py:1 - x (not blocking)\n"
     f"{SECOND_ONE.format(u=0, v=1)}\nREVIEW: CLOSE", "1 Critical, High or blocking findings lack a grade."),
])
def test_the_order_of_the_waits(item, reply, text):
    assert reviewed(item, reply, CR_HIGH)["question"]["text"] == text


# --- AC 6: the events ---


def review_ends(cfg) -> dict:
    return {e["role"]: e for e in events_of(cfg) if e["kind"] == "step_end" and e["role"] in ("reviewer",
                                                                                              "second-reviewer")}


def test_each_review_step_end_has_grades_and_the_reviewer_adds_second_review(item):
    second = ("[High] Certain a.py:1 - x\n[Medium] Likely b.py:2 - y\n[Low] c.py:3 - z\n[Low] Contrived d.py:4 - w\n"
              # a SECOND-REVIEW line in the second review is not its line: no second_review field there
              "SECOND-REVIEW: 4 findings (4 certain, 0 likely, 0 unlikely, 0 contrived, 0 not verified)\n"
              "CODE-REVIEW: 4 findings (0 critical, 1 high, 1 medium, 2 low)")
    reply = ("1. Unlikely [High] a.py:1 - a rare input\n2. Likely [Medium] b.py:2 - yes\n"
             "3. Not verified [Low] c.py:3 - n\n4. Contrived [Low] d.py:4 - no\n"
             "[Medium] Unlikely a.py:1 - x (not blocking)\n[Medium] Likely b.py:2 - y (not blocking)\n"
             "[Low] Not verified c.py:3 - z (not blocking)\n[Low] Contrived d.py:4 - w (not blocking)\n"
             "SECOND-REVIEW: 4 findings (0 certain, 1 likely, 1 unlikely, 1 contrived, 1 not verified)\nREVIEW: CLOSE")
    assert reviewed(item, reply, second)["status"] == "ready"
    ends = review_ends(item[0])
    assert ends["second-reviewer"]["grades"] == {"certain": 1, "likely": 1, "unlikely": 0, "contrived": 1,
                                                 "ungraded": 1}
    assert "second_review" not in ends["second-reviewer"]
    assert ends["reviewer"]["findings"] == {"critical": 0, "high": 0, "medium": 2, "low": 2}
    assert ends["reviewer"]["grades"] == {"certain": 0, "likely": 1, "unlikely": 1, "contrived": 1, "ungraded": 1}
    assert ends["reviewer"]["second_review"] == {"total": 4, "certain": 0, "likely": 1, "unlikely": 1,
                                                 "contrived": 1, "not_verified": 1}


def test_no_second_review_line_gives_no_field_and_ungraded_is_at_least_0(item):
    assert reviewed(item, "No findings.\n\nREVIEW: CLOSE", CR_CLEAN)["status"] == "ready"
    ends = review_ends(item[0])
    assert ends["reviewer"]["grades"] == dict.fromkeys(("certain", "likely", "unlikely", "contrived", "ungraded"), 0)
    assert "second_review" not in ends["reviewer"]
    # the CODE-REVIEW total is below the graded head lines: ungraded stays at 0
    (folder := Path(item[0]["state"]["home"]) / "x").mkdir()
    (folder / "reply.txt").write_text("[High] Certain a.py:1 - x\n" + CR_CLEAN, encoding="utf-8")
    step = {"run_folder": str(folder), "last_line": CR_CLEAN.splitlines()[-1]}
    assert machine.review_fields("second-reviewer", step)["grades"]["ungraded"] == 0


def test_a_codex_reply_is_read_from_its_final_message_not_its_event_stream(tmp_path):
    second = "[High] Certain a.py:1 - x\n[Medium] Likely b.py:2 - y\nCODE-REVIEW: 2 findings (0 critical, 1 high, 1 medium, 0 low)"
    (folder := tmp_path / "run").mkdir()
    codex_stream(folder, second)
    step = {"run_folder": str(folder), "last_line": second.splitlines()[-1]}
    assert machine.reply_path(step).endswith("stdout.txt")  # the reviewer still reads the whole stream
    assert machine.review_fields("second-reviewer", step)["grades"] == {"certain": 1, "likely": 1, "unlikely": 0,
                                                                        "contrived": 0, "ungraded": 0}
    # no final message, or an adapter that is not known: the lines of stdout.txt as they are
    (folder / "stdout.txt").write_text(second, encoding="utf-8")
    for counters in ({"adapter": "codex"}, {"adapter": "no-such-adapter"}, ["codex"]):
        (folder / "counters.json").write_text(json.dumps(counters), encoding="utf-8")
        assert machine.review_fields("second-reviewer", step)["grades"]["certain"] == 1, counters

def test_a_codex_review_pair_is_graded_and_verified_as_a_claude_pair(item, as_codex):
    second = ("[High] Certain a.py:1 - x\n[Medium] Likely b.py:2 - y\n"
              "CODE-REVIEW: 2 findings (0 critical, 1 high, 1 medium, 0 low)")
    reply = ("1. Certain [High] a.py:1 - the field is wrong\n2. Unlikely [Medium] b.py:2 - a rare input\n"
             "[High] Certain a.py:1 - x (blocking)\n[Medium] Unlikely b.py:2 - y (not blocking)\n"
             "SECOND-REVIEW: 2 findings (1 certain, 0 likely, 1 unlikely, 0 contrived, 0 not verified)\n"
             "REVIEW: REWORK - 1 blocking")
    item[2].add("rework", "REWORK: BLOCKED - stop here")
    st = reviewed(item, reply, second)
    assert (st["stage"], st["question"]["text"]) == ("rework", "The rework stopped: REWORK: BLOCKED - stop here")
    ends = review_ends(item[0])
    assert ends["second-reviewer"]["grades"] == {"certain": 1, "likely": 1, "unlikely": 0, "contrived": 0,
                                                 "ungraded": 0}
    assert ends["reviewer"]["second_review"] == {"total": 2, "certain": 1, "likely": 0, "unlikely": 1,
                                                 "contrived": 0, "not_verified": 0}


def test_an_unreadable_reply_gives_no_grades_and_the_third_review_never_has_them(tmp_path):
    step = {"run_folder": str(tmp_path / "gone"), "last_line": CR_CLEAN.splitlines()[-1]}
    assert machine.review_fields("second-reviewer", step) == {"findings": dict.fromkeys(machine.SEVERITIES, 0)}
    (tmp_path / "gone").mkdir()
    (tmp_path / "gone" / "reply.txt").write_text("[High] Certain a.py:1 - x\n", encoding="utf-8")
    assert "grades" not in machine.findings("third-reviewer", step)


# --- AC 8: the docs ---

ROOT = Path(machine.ROOT)
TRIAGE_RULE = ("**The probability grade.** Only a finding that the reviewer verified at its cite, graded Certain or"
               " Likely, starts a rework round. A finding that the reviewer did not verify goes to the follow-up list"
               " as not verified. A verified Medium finding goes to the follow-up Bug of the batch; it starts no round,"
               " which replaces the Medium row for the review.")


def test_the_docs_state_the_order_the_grade_and_the_events():
    from wb import events
    triage = (ROOT / "process" / "triage.md").read_text(encoding="utf-8").splitlines()
    assert triage[15].startswith("**A different severity.**") and triage[16] == "" and triage[17] == TRIAGE_RULE
    stages = next(x for x in (ROOT / "process" / "stages.md").read_text(encoding="utf-8").splitlines()
                  if "`role:second-reviewer`" in x and "prompts/code-review.md" in x)
    assert "first runs" in stages and "`role:reviewer` verifies each of its findings" in stages
    readme = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    second = readme.index("| review, Medium and High tier, and Low tier when the spec's Checks ask; it runs first |")
    assert second < readme.index("| review | `reviewer` |")
    assert "the last second review with an outcome after them |" in readme
    assert "the grade check counts n blocking lines" in readme and "**The grade check.**" in readme
    for key in machine.GRADE_TEXTS:
        assert f"`{key}`" in readme, key
    doc = " ".join(events.__doc__.split())
    assert "grades {certain, likely, unlikely, contrived, ungraded}" in doc
    assert "second_review {total, certain, likely, unlikely, contrived, not_verified}" in doc
    reviewer = (ROOT / "roles" / "reviewer.md").read_text(encoding="utf-8")
    assert "verifies each finding of the second review at its cite" in reviewer and "SECOND-REVIEW:" in reviewer
    assert "before the `reviewer`, which verifies its findings" in (ROOT / "roles" / "second-reviewer.md").read_text(
        encoding="utf-8")
