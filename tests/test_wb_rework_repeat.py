"""rework stops patching at a repeated finding."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from conftest import ROOT
from runner import UsageError
from wb import machine, state
from wb.cli import main
from wb_fakes import start


def _snapshot(cfg: dict) -> dict[str, bytes]:
    home = state.home(cfg)
    return {str(p.relative_to(home)): p.read_bytes() for p in sorted(home.rglob("*")) if p.is_file()}


# --- AC 5: the config ---


def test_rework_repeat_config_defaults_and_example():
    from wb import rework_repeat

    assert rework_repeat.settings({}) == {
        "margin": 3,
        "stopped_text": "The rework stopped: {line}",
        "repeat_text": "Rework round {round} stops at a repeated finding. Design question: {question}",
    }
    with (ROOT / "config" / "workbench.example.toml").open("rb") as f:
        example = tomllib.load(f)
    assert example["rework_repeat"] == rework_repeat.settings({})
    assert rework_repeat.settings(example) == rework_repeat.settings({})


@pytest.mark.parametrize("table", [
    {"margin": 0},
    {"margin": 20},
    {"stopped_text": "Stopped ({line})."},
    {"repeat_text": "R{round}: {question}"},
    {"margin": 5, "stopped_text": "S: {line}", "repeat_text": "Round {round:d}: {question}"},
])
def test_rework_repeat_config_accepts_valid_values(table):
    from wb import rework_repeat

    got = rework_repeat.settings({"rework_repeat": table})
    for k, v in table.items():
        assert got[k] == v


@pytest.mark.parametrize("table,key,kind", [
    ({"margin": -1}, "margin", "a whole number from 0 to 20"),
    ({"margin": 21}, "margin", "a whole number from 0 to 20"),
    ({"margin": 3.0}, "margin", "a whole number from 0 to 20"),
    ({"margin": True}, "margin", "a whole number from 0 to 20"),
    ({"margin": False}, "margin", "a whole number from 0 to 20"),
    ({"margin": "3"}, "margin", "a whole number from 0 to 20"),
    ({"margin": None}, "margin", "a whole number from 0 to 20"),
    ({"stopped_text": "line1\n{line}"}, "stopped_text", "1 line of text"),
    ({"stopped_text": "line1\r{line}"}, "stopped_text", "1 line of text"),
    ({"stopped_text": "   "}, "stopped_text", "1 line of text"),
    ({"stopped_text": 7}, "stopped_text", "1 line of text"),
    ({"stopped_text": "no placeholder"}, "stopped_text", "1 line of text"),
    ({"stopped_text": "{line} {extra}"}, "stopped_text", "1 line of text"),
    ({"stopped_text": "{line:d}"}, "stopped_text", "1 line of text"),
    ({"repeat_text": "a\n{round} {question}"}, "repeat_text", "1 line of text"),
    ({"repeat_text": "only {round}"}, "repeat_text", "1 line of text"),
    ({"repeat_text": "only {question}"}, "repeat_text", "1 line of text"),
    ({"repeat_text": "{round} {question} {extra}"}, "repeat_text", "1 line of text"),
    ({"repeat_text": "{round:s} {question}"}, "repeat_text", "1 line of text"),
    ({"repeat_text": "{round} {question"}, "repeat_text", "1 line of text"),
    ("not a table", "margin", "a whole number from 0 to 20"),
    ([], "margin", "a whole number from 0 to 20"),
])
def test_bad_rework_repeat_config(tmp_path, monkeypatch, capsys, table, key, kind):
    from wb import rework_repeat

    expected = f"the config key rework_repeat.{key} must be {kind}: see config/workbench.example.toml"
    with pytest.raises(UsageError) as exc:
        rework_repeat.settings({"rework_repeat": table})
    assert str(exc.value) == expected

    cfg, personas, r = start(tmp_path, monkeypatch)
    cfg["rework_repeat"] = table
    before = _snapshot(cfg)
    with pytest.raises(UsageError) as run_exc:
        machine.run_next(cfg, personas, "7")
    assert str(run_exc.value) == expected
    assert _snapshot(cfg) == before
    capsys.readouterr()
    assert main(["run-next", "7", "--foreground"], cfg=cfg, personas=personas) == 2
    assert capsys.readouterr().err == f"wb: {expected}\n"
    assert state.load(cfg, "7")["steps"] == []
    assert r.roles() == []


# --- AC 1: earlier rounds ---


def _step(tmp_path: Path, n: int, stage: str, role: str, outcome: dict | None,
          head_before: str | None = None, head_after: str | None = None, body: str = "") -> dict:
    run = tmp_path / "runs" / f"{n:03d}-{role}"
    run.mkdir(parents=True, exist_ok=True)
    (run / "reply.txt").write_text(body or f"reply {n}\n", encoding="utf-8")
    step = {"n": n, "stage": stage, "role": role, "run_folder": str(run), "outcome": outcome}
    if head_before is not None:
        step["head_before"] = head_before
    if head_after is not None:
        step["head_after"] = head_after
    return step


def _state_with(tmp_path: Path, steps: list[dict], answers: list[str] = ()) -> dict:
    spec = tmp_path / "spec.md"
    if not spec.exists():
        spec.write_text("# Spec\n", encoding="utf-8")
    st = state.new("7")
    st["spec"] = {"path": str(spec), "sha256": "0" * 64}
    st["work"] = {"folder": str(tmp_path / "work" / "7"), "branch": "feature/7", "base": "main"}
    st["steps"] = steps
    st["answers"] = list(answers)
    return st


@pytest.mark.parametrize("wrapped", [False, True], ids=["plain", "wrapped"])
def test_earlier_rounds_are_listed(tmp_path, wrapped):
    hb, ha = "a" * 40, "b" * 40
    steps = [
        _step(tmp_path, 1, "build", "builder", {"verdict": "READY"}, body="build\n"),
        _step(tmp_path, 2, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}, body="rev1\n"),
        _step(tmp_path, 3, "review", "second-reviewer", {"verdict": "CODE-REVIEW", "blocking": 1}, body="sec1\n"),
        _step(tmp_path, 4, "rework", "rework", {"verdict": "DONE"}, head_before=hb, head_after=ha),
        _step(tmp_path, 5, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}, body="rev2\n"),
        _step(tmp_path, 6, "review", "second-reviewer", {"verdict": "CODE-REVIEW", "blocking": 1}, body="sec2\n"),
    ]
    ans = tmp_path / "ans.md"
    ans.write_text("answer\n", encoding="utf-8")
    st = _state_with(tmp_path, steps, answers=[str(ans)])
    inputs_dir = None
    if wrapped:
        inputs_dir = tmp_path / "step-inputs"
        inputs_dir.mkdir()
    prompt = machine.write_prompt(st, "rework", tmp_path, inputs_dir).read_text(encoding="utf-8")
    head = prompt.split("\n\n<!--\n", 1)[0].splitlines()

    def expect_path(s):
        return str(inputs_dir / f"reply-{s['n']:03d}-{s['role']}.txt") if wrapped else machine.reply_path(s)

    want = [
        f"- Reply of step 5 (reviewer): {expect_path(steps[4])}",
        f"- Reply of step 6 (second-reviewer): {expect_path(steps[5])}",
        f"- Earlier review 1: reply of step 2 (reviewer): {expect_path(steps[1])}",
        f"- Earlier review 1: reply of step 3 (second-reviewer): {expect_path(steps[2])}",
        f"- Earlier rework 1: commits {hb}..{ha}",
    ]
    start_idx = head.index(want[0])
    assert head[start_idx:start_idx + len(want)] == want
    assert head.index(want[-1]) < next(i for i, x in enumerate(head) if x.startswith("- Owner answer:"))
    if wrapped:
        assert (inputs_dir / "reply-002-reviewer.txt").read_text(encoding="utf-8") == "rev1\n"
        assert (inputs_dir / "reply-003-second-reviewer.txt").read_text(encoding="utf-8") == "sec1\n"
        assert (inputs_dir / "reply-005-reviewer.txt").read_text(encoding="utf-8") == "rev2\n"
        assert (inputs_dir / "reply-006-second-reviewer.txt").read_text(encoding="utf-8") == "sec2\n"


def test_earlier_rounds_multi_round_blocked_and_no_outcome(tmp_path):
    h1, h2, h3 = "1" * 40, "2" * 40, "3" * 40
    steps = [
        _step(tmp_path, 1, "build", "builder", {"verdict": "READY"}),
        _step(tmp_path, 2, "review", "second-reviewer", {"verdict": "CODE-REVIEW", "blocking": 1}),
        _step(tmp_path, 3, "review", "reviewer", None),  # no outcome: skipped
        _step(tmp_path, 4, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}),
        _step(tmp_path, 5, "rework", "rework", {"verdict": "BLOCKED"}, head_before=h1, head_after=h1),
        _step(tmp_path, 6, "rework", "rework", {"verdict": "DONE"}, head_before=h1, head_after=h2),
        _step(tmp_path, 7, "review", "second-reviewer", {"verdict": "CODE-REVIEW", "blocking": 1}),
        _step(tmp_path, 8, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}),
        _step(tmp_path, 9, "rework", "rework", {"verdict": "DONE"}, head_before=h2, head_after=h3),
        _step(tmp_path, 10, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}),
    ]
    st = _state_with(tmp_path, steps)
    lines = machine.write_prompt(st, "rework", tmp_path).read_text(encoding="utf-8").splitlines()
    earlier = [x for x in lines if x.startswith("- Earlier ")]
    assert earlier == [
        f"- Earlier review 1: reply of step 2 (second-reviewer): {machine.reply_path(steps[1])}",
        f"- Earlier review 1: reply of step 4 (reviewer): {machine.reply_path(steps[3])}",
        f"- Earlier review 2: reply of step 7 (second-reviewer): {machine.reply_path(steps[6])}",
        f"- Earlier review 2: reply of step 8 (reviewer): {machine.reply_path(steps[7])}",
        f"- Earlier rework 1: commits {h1}..{h2}",
        f"- Earlier rework 2: commits {h2}..{h3}",
    ]


def test_no_earlier_round_has_no_earlier_lines(tmp_path):
    steps = [
        _step(tmp_path, 1, "build", "builder", {"verdict": "READY"}),
        _step(tmp_path, 2, "review", "second-reviewer", {"verdict": "CODE-REVIEW", "blocking": 1}),
        _step(tmp_path, 3, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}),
        _step(tmp_path, 4, "rework", "rework", {"verdict": "BLOCKED"}),
    ]
    st = _state_with(tmp_path, steps)
    lines = machine.write_prompt(st, "rework", tmp_path).read_text(encoding="utf-8").splitlines()
    assert not [x for x in lines if x.startswith("- Earlier ")]


def test_earlier_rework_without_heads_does_not_crash(tmp_path):
    steps = [
        _step(tmp_path, 1, "build", "builder", {"verdict": "READY"}),
        _step(tmp_path, 2, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}),
        _step(tmp_path, 3, "rework", "rework", {"verdict": "DONE"}),  # no head_before / head_after
        _step(tmp_path, 4, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}),
    ]
    st = _state_with(tmp_path, steps)
    lines = machine.write_prompt(st, "rework", tmp_path).read_text(encoding="utf-8").splitlines()
    assert [x for x in lines if x.startswith("- Earlier ")] == [
        f"- Earlier review 1: reply of step 2 (reviewer): {machine.reply_path(steps[1])}",
    ]


# --- AC 2: the flag ---


def _make_git_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a git repo with f.py (40 lines) in a build commit, then edit line 10 in a rework commit."""
    from wb_fakes import git

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "wb test")
    git(repo, "config", "user.email", "wb@example.invalid")
    lines = [f"line {i}\n" for i in range(1, 41)]
    (repo / "f.py").write_text("".join(lines), encoding="utf-8")
    git(repo, "add", "f.py")
    git(repo, "commit", "-q", "-m", "build")
    build_sha = git(repo, "rev-parse", "HEAD")

    lines[9] = "line 10 rework 1\n"
    (repo / "f.py").write_text("".join(lines), encoding="utf-8")
    git(repo, "add", "f.py")
    git(repo, "commit", "-q", "-m", "rework 1")
    rework1_sha = git(repo, "rev-parse", "HEAD")
    return repo, build_sha, rework1_sha


def test_repeated_cite_hit_and_miss(tmp_path):
    from wb import rework_repeat

    repo, build_sha, rw1_sha = _make_git_repo(tmp_path)
    reply_body = "\n".join([
        "[High] Certain f.py:12 - repeated bug (blocking)",
        "[Critical] Likely f.py:7 - boundary hit",
        "[High] Certain f.py:30 - far away miss (blocking)",
        "[High] Certain f.py:20 - build line only (blocking)",
        "[Medium] Certain f.py:10 - medium severity (not blocking)",
        "[High] Unlikely f.py:10 - unlikely grade (not blocking)",
        "[High] Contrived f.py:10 - contrived grade (not blocking)",
        "REVIEW: REWORK - 2 blocking",
    ])
    steps = [
        _step(tmp_path, 1, "build", "builder", {"verdict": "READY"}, head_before=build_sha, head_after=build_sha),
        _step(tmp_path, 2, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}),
        _step(tmp_path, 3, "rework", "rework", {"verdict": "DONE"}, head_before=build_sha, head_after=rw1_sha),
        _step(tmp_path, 4, "review", "reviewer", {"verdict": "REWORK", "blocking": 2}, body=reply_body),
    ]
    st = _state_with(tmp_path, steps)
    st["work"]["folder"] = str(repo)

    flags = rework_repeat.find_repeats({}, st)
    assert flags == [
        f"- Repeated cite: f.py:12 - rework 1 changed line 10 in {rw1_sha[:12]}",
        f"- Repeated cite: f.py:7 - rework 1 changed line 10 in {rw1_sha[:12]}",
    ]
    # Margin 0: cite 2 lines away misses; exact line hits
    assert rework_repeat.find_repeats({"rework_repeat": {"margin": 0}}, st) == []
    (Path(steps[3]["run_folder"]) / "reply.txt").write_text("[High] Certain f.py:10 - exact (blocking)\n",
                                                            encoding="utf-8")
    assert rework_repeat.find_repeats({"rework_repeat": {"margin": 0}}, st) == [
        f"- Repeated cite: f.py:10 - rework 1 changed line 10 in {rw1_sha[:12]}",
    ]


def test_repeated_cite_tie_nearest_eof_and_no_change_rework(tmp_path):
    from wb import rework_repeat
    from wb_fakes import git

    repo, build_sha, _ = _make_git_repo(tmp_path)
    # Start fresh from build_sha for rework 1 (line 8), rework 2 (no change), rework 3 (line 12 and line 40)
    git(repo, "reset", "-q", "--hard", build_sha)
    lines = (repo / "f.py").read_text(encoding="utf-8").splitlines(keepends=True)
    lines[7] = "line 8 rw1\n"
    (repo / "f.py").write_text("".join(lines), encoding="utf-8")
    git(repo, "add", "f.py")
    git(repo, "commit", "-q", "-m", "rw1")
    rw1 = git(repo, "rev-parse", "HEAD")

    lines[11] = "line 12 rw3\n"
    lines[39] = "line 40 rw3\n"
    (repo / "f.py").write_text("".join(lines), encoding="utf-8")
    git(repo, "add", "f.py")
    git(repo, "commit", "-q", "-m", "rw3")
    rw3 = git(repo, "rev-parse", "HEAD")

    reply_body = "\n".join([
        "[High] Certain f.py:10 - tie between 8 and 12 (blocking)",
        "[High] Likely f.py:11 - nearest is 12 (blocking)",
        "[Critical] Certain f.py:39 - near eof window cut off (blocking)",
    ])
    steps = [
        _step(tmp_path, 1, "build", "builder", {"verdict": "READY"}, head_before=build_sha, head_after=build_sha),
        _step(tmp_path, 2, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}),
        _step(tmp_path, 3, "rework", "rework", {"verdict": "DONE"}, head_before=build_sha, head_after=rw1),
        _step(tmp_path, 4, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}),
        _step(tmp_path, 5, "rework", "rework", {"verdict": "DONE"}, head_before=rw1, head_after=rw1),  # no change
        _step(tmp_path, 6, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}),
        _step(tmp_path, 7, "rework", "rework", {"verdict": "DONE"}, head_before=rw1, head_after=rw3),
        _step(tmp_path, 8, "review", "reviewer", {"verdict": "REWORK", "blocking": 3}, body=reply_body),
    ]
    st = _state_with(tmp_path, steps)
    st["work"]["folder"] = str(repo)
    assert rework_repeat.find_repeats({}, st) == [
        f"- Repeated cite: f.py:10 - rework 1 changed line 8 in {rw1[:12]}",
        f"- Repeated cite: f.py:11 - rework 3 changed line 12 in {rw3[:12]}",
        f"- Repeated cite: f.py:39 - rework 3 changed line 40 in {rw3[:12]}",
    ]

    # A no-change rework at build_sha must never flag the build commit
    no_change_steps = [
        _step(tmp_path, 1, "build", "builder", {"verdict": "READY"}, head_before=build_sha, head_after=build_sha),
        _step(tmp_path, 2, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}),
        _step(tmp_path, 3, "rework", "rework", {"verdict": "DONE"}, head_before=build_sha, head_after=build_sha),
        _step(tmp_path, 4, "review", "reviewer", {"verdict": "REWORK", "blocking": 1},
              body="[High] Certain f.py:20 - build commit line (blocking)\n"),
    ]
    st2 = _state_with(tmp_path, no_change_steps)
    st2["work"]["folder"] = str(repo)
    assert rework_repeat.find_repeats({}, st2) == []


def test_repeated_cite_endings_no_flag_no_stop(tmp_path):
    from wb import rework_repeat

    repo, build_sha, rw1_sha = _make_git_repo(tmp_path)
    bad_cites = "\n".join([
        "[High] Certain missing.py:10 - missing file (blocking)",
        "[High] Certain f.py:999 - past end of file (blocking)",
        "[High] Certain f.py:10-12 - line range (blocking)",
        "[High] Certain f.py - no line number (blocking)",
        "[High] Certain f.py:0 - line zero (blocking)",
        "[High] Certain :10 - no path (blocking)",
    ])
    steps = [
        _step(tmp_path, 1, "build", "builder", {"verdict": "READY"}, head_before=build_sha, head_after=build_sha),
        _step(tmp_path, 2, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}),
        _step(tmp_path, 3, "rework", "rework", {"verdict": "DONE"}, head_before=build_sha, head_after=rw1_sha),
        _step(tmp_path, 4, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}, body=bad_cites),
    ]
    st = _state_with(tmp_path, steps)
    st["work"]["folder"] = str(repo)
    assert rework_repeat.find_repeats({}, st) == []

    # Non-git folder: blame fails, no flag, no stop
    st["work"]["folder"] = str(tmp_path / "not-a-git-repo")
    (Path(steps[3]["run_folder"]) / "reply.txt").write_text("[High] Certain f.py:10 - bug\n", encoding="utf-8")
    assert rework_repeat.find_repeats({}, st) == []

    # No earlier round: no flags
    st_first = _state_with(tmp_path, [steps[0], steps[3]])
    st_first["work"]["folder"] = str(repo)
    assert rework_repeat.find_repeats({}, st_first) == []


def test_finish_review_stores_repeats_for_prompt_and_close_clears(tmp_path):
    from wb import tracker
    from wb_fakes import make_cfg

    cfg, _ = make_cfg(tmp_path)
    repo, build_sha, rw1_sha = _make_git_repo(tmp_path)
    steps = [
        _step(tmp_path, 1, "build", "builder", {"verdict": "READY"}, head_before=build_sha, head_after=build_sha),
        _step(tmp_path, 2, "review", "reviewer", {"verdict": "REWORK", "blocking": 1}),
        _step(tmp_path, 3, "rework", "rework", {"verdict": "DONE"}, head_before=build_sha, head_after=rw1_sha),
        _step(tmp_path, 4, "review", "reviewer", {"verdict": "REWORK", "blocking": 1},
              body="[High] Certain f.py:11 - again (blocking)\nREVIEW: REWORK - 1 blocking\n"),
    ]
    st = _state_with(tmp_path, steps)
    st["work"]["folder"] = str(repo)
    st["limits"]["rounds"] = 2
    st["stage"] = "review"
    st["review_pass"] = {"reviewer": 1, "second-reviewer": 0}
    tr = tracker.make(cfg)
    tr.create("7", "t", "In Review")

    machine._finish_review(cfg, tr, st, steps[3]["run_folder"])
    expected_flag = f"- Repeated cite: f.py:11 - rework 1 changed line 10 in {rw1_sha[:12]}"
    assert st["records"]["repeats"] == [expected_flag]
    prompt_lines = machine.write_prompt(st, "rework", tmp_path).read_text(encoding="utf-8").splitlines()
    assert expected_flag in prompt_lines
    assert prompt_lines.index(f"- Earlier rework 1: commits {build_sha}..{rw1_sha}") < prompt_lines.index(expected_flag)

    # At 0 blocking (CLOSE), stale flags are cleared to []
    st["stage"] = "review"
    st["review_pass"] = {"reviewer": 0, "second-reviewer": 0}
    machine._finish_review(cfg, tr, st, steps[3]["run_folder"])
    assert st["records"]["repeats"] == []


# --- AC 3: the rule ---


REPEAT_RULE = (
    "- **Repeated findings.** A finding repeats when it cites code that an earlier rework round changed"
    " (each `- Repeated cite:` line is 1), or when it has the defect class of a finding of an earlier review."
    " Only a finding graded Certain or Likely counts. Do not patch a repeated finding. Apply the structural fix"
    " that the reviewer names. If the reviewer names none, or the fix is outside the spec, end with"
    " `REWORK: BLOCKED - repeated finding: <the design question>`."
)


def test_rework_prompt_has_the_repeat_rule():
    lines = (ROOT / "prompts" / "rework.md").read_text(encoding="utf-8").splitlines()
    assert lines[24] == "- Make 1 repair for each finding, with a test that fails without the repair and passes with it."
    assert lines[25] == REPEAT_RULE
    assert lines[35] == ("2. Read the spec, the review replies, `AGENTS.md`, the decision rights"
                         " (`process/decision-rights.md`) and the Builder part of `process/meeseeks.md`.")
    assert lines[59:65] == [
        "The last line of your reply is exactly 1 of these, with the reason filled in:",
        "",
        "```",
        "REWORK: DONE",
        "REWORK: BLOCKED - <reason>",
        "```",
    ]


# --- AC 4: the stop ---


GO = "SPEC-CHECK 7: GO"
CR_CLEAN = "No findings.\n\nCODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"
REV_ONE = "[High] Certain a.py:1 - defect (blocking)\n\nREVIEW: REWORK - 1 blocking"


def _setup_to_rework(tmp_path, monkeypatch, rework_reply: str, extra_cfg: dict | None = None):
    from wb_fakes import HEAD

    cfg, personas, r = start(tmp_path, monkeypatch)
    if extra_cfg:
        cfg["rework_repeat"] = extra_cfg
    r.add("spec-checker", GO).add("builder", "BUILD: READY " + HEAD)
    r.add("second-reviewer", CR_CLEAN).add("reviewer", REV_ONE)
    r.add("rework", rework_reply)
    return cfg, personas, r


def test_rework_blocked_repeated_finding_uses_repeat_text_and_keeps_answer_buttons(tmp_path, monkeypatch):
    from wb import pages

    reply = "A) Keep the current parser.\nB) Rewrite the parser.\nREWORK: BLOCKED - repeated finding:   pick A or B  "
    cfg, personas, _ = _setup_to_rework(tmp_path, monkeypatch, reply)
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"], st["question"]["case"]) == ("rework", "waiting", 2)
    assert st["question"]["text"] == "Rework round 1 stops at a repeated finding. Design question: pick A or B"
    assert st["rounds_used"] == 0
    assert pages.options(st["question"]) == ["A) Keep the current parser.", "B) Rewrite the parser."]


def test_rework_blocked_round_two_uses_rounds_used_plus_one(tmp_path, monkeypatch):
    from wb_fakes import HEAD

    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", GO).add("builder", "BUILD: READY " + HEAD)
    r.add("second-reviewer", CR_CLEAN, CR_CLEAN).add("reviewer", REV_ONE, REV_ONE)
    r.add("rework", "REWORK: DONE", "REWORK: BLOCKED - repeated finding: split the module?")
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"], st["question"]["case"], st["rounds_used"]) == ("rework", "waiting", 2, 1)
    assert st["question"]["text"] == "Rework round 2 stops at a repeated finding. Design question: split the module?"


@pytest.mark.parametrize("line", [
    "REWORK: BLOCKED - other",
    "REWORK: BLOCKED - repeated finding: ",
    "REWORK: BLOCKED - repeated finding:    ",
])
def test_rework_blocked_other_and_blank_question_use_stopped_text(tmp_path, monkeypatch, line):
    from wb import rework_repeat

    cfg, personas, _ = _setup_to_rework(tmp_path, monkeypatch, line)
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"], st["question"]["case"], st["rounds_used"]) == ("rework", "waiting", 2, 0)
    assert st["question"]["text"] == f"The rework stopped: {line.strip()}"
    # Unstripped blank question directly in blocked_text also falls back to stopped_text
    assert rework_repeat.blocked_text(cfg, st, line) == f"The rework stopped: {line}"


def test_rework_blocked_uses_custom_config_texts(tmp_path, monkeypatch):
    custom = {"stopped_text": "Halted: {line}", "repeat_text": "Round {round} repeat: {question}"}
    cfg, personas, _ = _setup_to_rework(tmp_path, monkeypatch, "REWORK: BLOCKED - repeated finding: choose X", custom)
    assert machine.run_next(cfg, personas, "7")["question"]["text"] == "Round 1 repeat: choose X"

    other = tmp_path / "b"
    other.mkdir()
    cfg2, personas2, _ = _setup_to_rework(other, monkeypatch, "REWORK: BLOCKED - other", custom)
    assert machine.run_next(cfg2, personas2, "7")["question"]["text"] == "Halted: REWORK: BLOCKED - other"


# --- AC 6: the docs ---


def test_docs_state_rework_inputs_and_stop():
    role_text = (ROOT / "roles" / "rework.md").read_text(encoding="utf-8")
    input_line = next(x for x in role_text.splitlines() if x.startswith("**Input:**"))
    does_block = role_text.split("**Does:**", 1)[1].split("**Never:**", 1)[0]
    assert "earlier rounds" in input_line and "repeated-cite" in input_line
    assert "repeated finding" in does_block and "REWORK: BLOCKED - repeated finding:" in does_block

    stages = (ROOT / "process" / "stages.md").read_text(encoding="utf-8").splitlines()
    step1 = stages[41]
    assert step1.startswith("1. If the `role:reviewer`")
    assert "earlier rounds" in step1 and "`config:rework_repeat.margin`" in step1
    assert "REWORK: BLOCKED - repeated finding:" in step1

    readme = (ROOT / "wb" / "README.md").read_text(encoding="utf-8").splitlines()
    prompt_row = next(x for x in readme if x.startswith("| rework | `rework` |"))
    blocked_row = next(x for x in readme if x.startswith("| rework | `REWORK: BLOCKED - <reason>` |"))
    assert "earlier review rounds" in prompt_row and "- Repeated cite:" in prompt_row and "[rework_repeat]" in prompt_row
    assert "repeated finding: " in blocked_row and "rework_repeat.repeat_text" in blocked_row
    assert "rework_repeat.stopped_text" in blocked_row





