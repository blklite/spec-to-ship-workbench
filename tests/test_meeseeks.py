"""the session rules are in 1 file, process/meeseeks.md, with a part for each role."""

from __future__ import annotations

import re

from conftest import ROOT

MEESEEKS = ROOT / "process" / "meeseeks.md"
PARTS = ["Everyone", "Orchestrator", "Batch session", "Builder"]
RULES_OF_PART = {"Everyone": range(1, 5), "Orchestrator": range(5, 14), "Batch session": range(14, 20), "Builder": range(0)}
RULE_9 = 'On "merge it", the session that holds the item runs the merge.'
POINTER = "the Builder part of `process/meeseeks.md`"


def _text() -> str:
    return MEESEEKS.read_text(encoding="utf-8")


def _rules() -> dict[int, str]:
    """Each numbered rule line, by its number; 1 line for each rule."""
    return {int(m[1]): m[2] for m in re.finditer(r"^(\d+)\. (.*)$", _text(), re.M)}


def _parts() -> dict[str, str]:
    chunks = re.split(r"^## (.+)$", _text(), flags=re.M)
    return dict(zip(chunks[1::2], chunks[2::2]))


def test_the_four_parts_and_eighteen_rules():
    """AC 1: the title, the intro, the 4 parts in order, rules 1 to 18, each with a dated source."""
    text = _text()
    assert text.startswith("# Session rules\n")
    assert re.findall(r"^## (.+)$", text, re.M) == PARTS
    intro = text.split("\n## ", 1)[0].split("\n", 1)[1].strip()
    assert "\n\n" not in intro, "the intro is 1 paragraph"
    for term in ("orchestrator", "batch session", "runner session", "builder"):
        assert term in intro.lower(), term
    numbers = [int(n) for n in re.findall(r"^(\d+)\. ", text, re.M)]
    assert numbers == list(range(1, 20))
    for number, line in _rules().items():
        date = r"20\d\d-1[12]-\d\d" if number in (18, 19) else "2026-11-2"
        assert re.search(date, line), f"rule {number} has no dated source"
        assert line.rstrip().endswith(")"), f"rule {number} does not end with its source"
    for part, body in _parts().items():
        assert [int(n) for n in re.findall(r"^(\d+)\. ", body, re.M)] == list(RULES_OF_PART[part]), part


def test_the_three_exact_fragments():
    """AC 2: the 3 fragments of rules 9, 10 and 16 stay exact."""
    rules = _rules()
    assert RULE_9 in rules[9]
    assert rules[10].startswith("Each deploy and each merge has 1 owner")
    assert rules[16].startswith("Do not raise a limit")


def test_the_builder_part_points_to_the_prompt_and_the_decision_rights():
    """AC 2: the Builder part has no rule, only a pointer."""
    builder = _parts()["Builder"]
    assert "prompts/build.md" in builder and "decision-rights.md" in builder


def test_the_merge_rule_in_decision_rights_and_stages():
    """AC 3: after the owner's approval, the session that holds the item runs the merge."""
    rights = (ROOT / "process" / "decision-rights.md").read_text(encoding="utf-8")
    bullet = next(x for x in rights.splitlines() if x.startswith("- **A merge, and a write to live data.**"))
    assert bullet.endswith(
        " After the owner's approval in words, the session that holds the item runs the merge,"
        " and the owner gets no merge command to run ([meeseeks.md](meeseeks.md)).")
    assert "For a Low tier item with all checks green, 1 approval from the owner covers the merge and the live write." in bullet
    stages = (ROOT / "process" / "stages.md").read_text(encoding="utf-8")
    stage_6 = stages[stages.index("### Stage 6"):stages.index("## The stage machine")]
    assert ("\n- Only then is the change reported as ready to merge; the owner approves each merge and each deploy,"
            " unless the approval above covers it, and the session that holds the item runs them"
            " ([meeseeks.md](meeseeks.md)).\n") in stage_6
    assert "the owner merges" not in stage_6


def _step(path, number: int) -> str:
    job = path.read_text(encoding="utf-8").split("## The job", 1)[1].split("\n## ", 1)[0]
    return re.search(rf"^{number}\. .*$", job, re.M)[0]


def test_builder_prompts_point_to_the_builder_part():
    """AC 4: step 1 of the build prompt and step 2 of the rework prompt point to the Builder part."""
    assert POINTER in _step(ROOT / "prompts" / "build.md", 1)
    assert POINTER in _step(ROOT / "prompts" / "rework.md", 2)


def test_rule_9_is_in_one_file():
    """AC 4: pointers, no copies: the rule 9 fragment is only in process/meeseeks.md."""
    holders = [p.relative_to(ROOT).as_posix() for folder in ("process", "prompts")
               for p in sorted((ROOT / folder).rglob("*")) if p.is_file() and RULE_9 in p.read_text(encoding="utf-8")]
    assert holders == ["process/meeseeks.md"]


def test_rule_6_lets_merge_it_approve_a_merge():
    """Rework: rule 6 (free text) and rule 9 ("merge it") do not conflict; the owner's ruling adds the exception."""
    assert 'Free text is never an approval, except "merge it" for a merge (rule 9).' in _rules()[6]


def test_rule_17_sends_an_item_deploy_through_the_session_that_holds_it():
    """Rework: rule 17 (the runner session) and rule 10 (1 owner of each deploy) do not conflict."""
    rule_17 = _rules()[17]
    assert rule_17.startswith("Do not deploy yourself: the session that holds the item asks the runner session"
                              " to run its deploy (rule 10).")
    assert "Do not deploy: ask the runner session." not in rule_17


def test_stage_6_sends_a_deploy_through_the_runner_session():
    """Rework 2: the exact AC 3 line says the session that holds the item runs each deploy; rule 17 says the
    runner session runs it. A next bullet of stage 6 states the deploy case, so the 2 files agree."""
    stages = (ROOT / "process" / "stages.md").read_text(encoding="utf-8")
    stage_6 = stages[stages.index("### Stage 6"):stages.index("## The stage machine")]
    lines = stage_6.splitlines()
    exact = next(i for i, x in enumerate(lines) if x.startswith("- Only then is the change reported as ready to merge;"))
    performs = next(i for i, x in enumerate(lines) if x.startswith("- The script performs each approved step"))
    deploy = next((i for i, x in enumerate(lines) if x.startswith("- **A deploy.**")), None)
    assert deploy is not None, "stage 6 has no bullet for the deploy case"
    assert deploy > max(exact, performs), "the deploy bullet follows the 2 general lines that it narrows"
    assert ("the session that holds the item does not deploy itself: it asks the runner session to run the deploy"
            " ([meeseeks.md](meeseeks.md), rule 17)") in lines[deploy]


def test_rule_18_requires_wb_wait():
    """rule 18 is the last Batch session rule and requires wb wait / wb_wait."""
    expected = (
        "To wait for an item, run `wb wait <id>` or call `wb_wait`, and act on its line."
        " Never wait with a `sleep` loop or repeated `wb status` calls."
        " (2026-12-02: sessions cost more than the steps.)"
    )
    assert _rules().get(18) == expected
    batch_numbers = [int(n) for n in re.findall(r"^(\d+)\. ", _parts()["Batch session"], re.M)]
    assert batch_numbers[-1] == 19

