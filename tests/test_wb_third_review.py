"""the third review. The run-next that sets a Medium or High item ready starts 1 detached child
for the pushed head and goes on; the child reviews a snapshot on its own runner, takes no lock, writes no state
and appends 1 section to third-review.md."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from conftest import ROOT
from runner import UsageError
from wb import deliver, machine, run, state, third
from wb.cli import main
from wb_fakes import GOOD_SPEC_TEXT, HEAD, commit, git, start

GO = "Notes.\n\nSPEC-CHECK 7: GO"
READY = "Built.\n\nBUILD: READY " + HEAD
CLOSE = "Review.\n\nREVIEW: CLOSE"
REWORK = ("Review.\n\n[Critical] Certain a.py:1 - data loss (blocking)\n"
          "[High] Likely b.py:2 - a wrong field (blocking)\n\nREVIEW: REWORK - 2 blocking")
CR_CLEAN = "No findings.\n\nCODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"
DONE = "Repaired.\n\nREWORK: DONE"


class Spawns:
    """The fake run.spawn: it records each argv and starts a child that sleeps 5 s in place of the review."""

    def __init__(self, monkeypatch):
        self.argv, self.procs, self.times = [], [], []

        def spawn(argv, log):
            self.argv.append(argv)
            self.times.append(time.monotonic())
            log.parent.mkdir(parents=True, exist_ok=True)
            self.procs.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"]))
            return self.procs[-1]

        monkeypatch.setattr(run, "spawn", spawn)

    def stop(self):
        for p in self.procs:
            p.kill()
            p.wait()


@pytest.fixture
def spawns(monkeypatch):
    s = Spawns(monkeypatch)
    yield s
    s.stop()


def item(tmp_path, monkeypatch, tier="Medium", switch=True, item_id="7"):
    """An item after intake whose roles reply as on the good path, unless a test queues other replies first."""
    cfg, personas, r = start(tmp_path, monkeypatch, item_id=item_id, spec_text=GOOD_SPEC_TEXT.replace(
        "**Tier:** Medium", f"**Tier:** {tier}"))
    cfg["review"]["third_reviewer"] = switch
    if item_id != "7":  # the spec check names its item
        r.add("spec-checker", GO.replace("SPEC-CHECK 7:", f"SPEC-CHECK {item_id}:"))
    if tier == "High":  # the build waits for the owner's approval
        st = state.load(cfg, "7")
        st["approvals"].append({"kind": "high", "head": "x", "time": "2026-11-21T00:00:00Z"})
        state.save(cfg, st)
    return cfg, personas, happy(r)


def happy(r):
    """The good reply of each role whose queue is empty; a queue that a test fills later goes first."""
    for role, text in (("spec-checker", GO), ("builder", READY), ("reviewer", CLOSE), ("second-reviewer", CR_CLEAN)):
        if not r.queues[role]:
            r.add(role, text)
    return r


@pytest.mark.parametrize("tier", ["Medium", "High"])
def test_ready_spawns_one_child_and_returns(tmp_path, monkeypatch, spawns, tier):
    cfg, personas, r = item(tmp_path, monkeypatch, tier)
    st = machine.run_next(cfg, personas, "7")
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    assert spawns.argv == [[sys.executable, "-m", "wb", "third-review", "7", "--head", st["pushed"]]]
    # run-next is back while the child still sleeps
    assert time.monotonic() - spawns.times[0] < 4 and spawns.procs[0].poll() is None
    assert state.load(cfg, "7")["status"] == "ready"  # the child started after the save of ready
    assert (state.item_dir(cfg, "7") / "third" / st["pushed"][:7]).is_dir()


def test_the_review_roles_stay_claude_and_codex(tmp_path, monkeypatch, spawns):
    cfg, personas, r = item(tmp_path, monkeypatch)
    st = machine.run_next(cfg, personas, "7")
    assert r.roles() == ["spec-checker", "builder", "second-reviewer", "reviewer"]
    assert "third-reviewer" not in [s["role"] for s in st["steps"]] and len(spawns.argv) == 1


def test_no_child_low_tier(tmp_path, monkeypatch, spawns):
    cfg, personas, r = item(tmp_path, monkeypatch, "Low")
    assert machine.run_next(cfg, personas, "7")["status"] == "ready" and spawns.argv == []


def test_no_child_switch_off(tmp_path, monkeypatch, spawns):
    cfg, personas, r = item(tmp_path, monkeypatch, switch=False)
    assert machine.run_next(cfg, personas, "7")["status"] == "ready" and spawns.argv == []
    del cfg["review"]["third_reviewer"]  # a local config of before the switch
    st = state.load(cfg, "7")
    st.update(stage="delivery", status="running")
    state.save(cfg, st)
    assert machine.run_next(cfg, personas, "7")["status"] == "ready" and spawns.argv == []


def test_no_child_in_a_rework_round(tmp_path, monkeypatch, spawns):
    cfg, personas, r = item(tmp_path, monkeypatch)
    seen = []
    real = machine.advance

    def advance(cfg, tr, st, role, step):
        real(cfg, tr, st, role, step)
        if st["stage"] == "rework":
            seen.append(list(spawns.argv))

    monkeypatch.setattr(machine, "advance", advance)
    r.queues["reviewer"][:] = []
    r.add("reviewer", REWORK, CLOSE).add("rework", DONE)
    st = machine.run_next(cfg, personas, "7")
    assert seen == [[]]  # the review with blocking findings started no child
    assert st["status"] == "ready" and len(spawns.argv) == 1 and spawns.argv[0][-1] == st["pushed"]


def test_codex_unavailable_is_ready_not_verified_and_starts_1_child(tmp_path, monkeypatch, spawns):
    cfg, personas, r = item(tmp_path, monkeypatch)
    cfg["runners"]["fake-second-reviewer"]["command"] = "no-such-cli-for-the-workbench"
    saved = []
    monkeypatch.setattr(run, "spawn", lambda argv, log: saved.append(state.load(cfg, "7")["status"]))
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "ready" and "second review did not run" in st["not_verified"][0]
    assert saved == ["ready"]


def test_the_same_head_starts_no_second_child(tmp_path, monkeypatch, spawns):
    cfg, personas, r = item(tmp_path, monkeypatch)
    st = machine.run_next(cfg, personas, "7")
    st.update(stage="delivery", status="running")  # ready again at the same head
    state.save(cfg, st)
    assert machine.run_next(cfg, personas, "7")["status"] == "ready" and len(spawns.argv) == 1


def test_a_run_next_of_a_ready_item_starts_no_child(tmp_path, monkeypatch, spawns):
    cfg, personas, r = item(tmp_path, monkeypatch)
    st = machine.run_next(cfg, personas, "7")
    for p in (state.item_dir(cfg, "7") / "third").iterdir():
        p.rmdir()
    assert machine.run_next(cfg, personas, "7") == st and len(spawns.argv) == 1


# --- AC 2: the child ---------------------------------------------------------------------------------------------

SIGN_IN = (".gemini", "antigravity-cli", "antigravity-oauth-token")


def ready_item(tmp_path, monkeypatch, item_id="7"):
    """A Medium item at ready whose pushed head adds 1 file, and a role map with [roles.third-reviewer]."""
    cfg, personas, r = item(tmp_path, monkeypatch, item_id=item_id)
    monkeypatch.setattr(run, "spawn", lambda argv, log: None)
    st = machine.run_next(cfg, personas, item_id)
    assert st["status"] == "ready"
    work = Path(st["work"]["folder"])
    (work / "widget.txt").write_text("a new line\n", encoding="utf-8")
    git(work, "add", "widget.txt")
    st["pushed"] = commit(work, "add the widget")
    state.save(cfg, st)
    personas["roles"]["third-reviewer"] = {"persona": "lisa", "runner": "neon-test"}
    return cfg, personas, st


class Steps:
    """The fake run_step of the child: it records each call, runs plant(snapshot) and returns status."""

    def __init__(self, monkeypatch, status="OK", line=CR_CLEAN.splitlines()[-1], usd=0.25, plant=None,
                 error=None, text=CR_CLEAN):
        self.calls, self.seen = [], {}

        def step(folder, prompt, timeout, runner, out, *, cfg=None):
            self.calls.append({"folder": Path(folder), "prompt": Path(prompt).read_bytes(), "timeout": timeout,
                               "runner": runner, "out": Path(out)})
            inputs = Path(str(folder) + ".step") / "inputs"
            self.seen = {"diff": (inputs / "diff.patch").read_text(encoding="utf-8"),
                         "inputs": sorted(p.name for p in inputs.iterdir()),
                         "head": machine.head(folder), "remotes": git(Path(folder), "remote")}
            if plant:
                plant(Path(folder))
            if error:
                raise error
            (Path(out) / "reply.txt").write_text(text, encoding="utf-8")
            return {"status": status, "last_line": line if status == "OK" else None, "usd": usd, "seconds": 12.5,
                    "reason": line if status == "OK" else f"the step ended {status}", "run_folder": str(out)}

        monkeypatch.setattr(third, "run_step", step)


def snap_of(cfg, st) -> Path:
    return Path(cfg["work"]["home"]) / f"7-n{st['pushed'][:7]}"


def plant_sign_in_and_hook(snap: Path) -> None:
    home = Path(str(snap) + ".step") / "home"
    token = home.joinpath(*SIGN_IN)
    token.parent.mkdir(parents=True)
    token.write_text("a sign-in copy", encoding="utf-8")
    token.chmod(0o600)
    (home / "neon-hook.jsonl").write_text('{"decision": "allow"}\n', encoding="utf-8")


@pytest.mark.parametrize("status", ["OK", "FAILED"])
def test_child_runs_one_step_900s(tmp_path, monkeypatch, status):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    steps = Steps(monkeypatch, status=status)
    third.review(cfg, personas, "7", st["pushed"])
    assert len(steps.calls) == 1  # never retried, also after FAILED
    call = steps.calls[0]
    assert call["timeout"] == 900 and call["runner"] == "neon-test" and call["folder"] == snap_of(cfg, st)
    assert call["out"] == state.item_dir(cfg, "7") / "third" / st["pushed"][:7]
    assert steps.seen["head"] == st["pushed"] and steps.seen["remotes"] == ""  # the snapshot: the head, no remote
    assert "+a new line" in steps.seen["diff"] and "widget.txt" in steps.seen["diff"]
    assert steps.seen["inputs"] == ["diff.patch", "reply-002-builder.txt", "spec.md"]
    prompt = call["prompt"].decode("utf-8")
    inputs = Path(str(snap_of(cfg, st)) + ".step") / "inputs"
    assert f"- Work folder: {snap_of(cfg, st)}\n" in prompt and f"- Spec: {inputs / 'spec.md'}\n" in prompt
    assert f"- Reply of step 2 (builder): {inputs / 'reply-002-builder.txt'}\n" in prompt
    assert f"- Diff: {inputs / 'diff.patch'}\n" in prompt and "You can not run git" in prompt
    assert call["prompt"].endswith((ROOT / "prompts" / "code-review.md").read_bytes())


def test_the_inputs_hold_the_owner_answers(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    machine.store(cfg, st, b"An answer.\n")
    st = state.load(cfg, "7")
    st["status"] = "ready"
    state.save(cfg, st)
    steps = Steps(monkeypatch)
    third.review(cfg, personas, "7", st["pushed"])
    assert "answer-001.md" in steps.seen["inputs"] and "- Owner answer: " in steps.calls[0]["prompt"].decode()


def _files(cfg) -> dict:
    home = state.home(cfg)
    return {p.relative_to(home).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in home.rglob("*") if p.is_file() and p.relative_to(home).parts[1:2] not in (("third",),
                                                                                                ("third-review.md",))}


def test_child_writes_no_state(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    before = _files(cfg)
    assert "7/state.json" in before and "events.jsonl" in before and "7/tracker.json" in before
    Steps(monkeypatch)
    assert third.review(cfg, personas, "7", st["pushed"])["status"] == "done"
    after = _files(cfg)
    old, now = before["events.jsonl"][0], after["events.jsonl"][0]
    assert {k: v for k, v in after.items() if k != "events.jsonl"} == {
        k: v for k, v in before.items() if k != "events.jsonl"}  # only third/ and third-review.md are new
    added = now[len(old):].decode("utf-8").splitlines()  # events.jsonl gains only the 1 step_end line
    assert now.startswith(old) and len(added) == 1
    assert json.loads(added[0])["kind"] == "step_end" and json.loads(added[0])["role"] == "third-reviewer"
    new = {p.relative_to(state.home(cfg)).as_posix() for p in state.home(cfg).rglob("*") if p.is_file()} - set(before)
    assert all(p.startswith("7/third/") or p == "7/third-review.md" for p in new), new


@pytest.mark.parametrize("end", ["OK", "TIMEOUT", "error"])
def test_snapshot_and_step_removed(tmp_path, monkeypatch, end):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    Steps(monkeypatch, status="OK" if end == "error" else end, plant=plant_sign_in_and_hook,
          error=OSError("the step broke") if end == "error" else None)
    r = third.review(cfg, personas, "7", st["pushed"])
    snap = snap_of(cfg, st)
    assert not snap.exists() and not Path(str(snap) + ".step").exists()
    assert r["status"] == ("done" if end == "OK" else "not run") and r["cleanup"] == []


def test_no_sign_in_copy_after_timeout(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    Steps(monkeypatch, status="TIMEOUT", plant=plant_sign_in_and_hook)
    third.review(cfg, personas, "7", st["pushed"])
    assert not Path(str(snap_of(cfg, st)) + ".step").joinpath("home", *SIGN_IN).exists()


def test_hook_log_kept(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    Steps(monkeypatch, status="TIMEOUT", plant=plant_sign_in_and_hook)
    third.review(cfg, personas, "7", st["pushed"])
    kept = state.item_dir(cfg, "7") / "third" / st["pushed"][:7] / "neon-hook.jsonl"
    assert kept.read_text(encoding="utf-8") == '{"decision": "allow"}\n'


def test_a_snapshot_left_by_a_dead_child_is_replaced(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    snap = snap_of(cfg, st)
    (snap / "old").mkdir(parents=True)
    Path(str(snap) + ".step").mkdir()
    steps = Steps(monkeypatch)
    assert third.review(cfg, personas, "7", st["pushed"])["status"] == "done" and len(steps.calls) == 1
    assert not snap.exists()


def test_commands_proceed_while_child_runs(tmp_path, monkeypatch):
    """The child holds no lock: run-next, record, deliver and rework of the item run while it reviews."""
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    going, release = threading.Event(), threading.Event()
    Steps(monkeypatch, plant=lambda snap: (going.set(), release.wait(30)))
    monkeypatch.setattr(deliver, "chain", lambda cfg, item_id: "WAIT a fake chain")
    child = threading.Thread(target=third.review, args=(cfg, personas, "7", st["pushed"]))
    child.start()
    try:
        assert going.wait(30)
        answer = tmp_path / "rework.md"
        answer.write_text("Repair the Medium finding.\n", encoding="utf-8")
        for argv in (["run-next", "7", "--foreground"], ["record", "7", "follow-up", "--item", "8"],
                     ["deliver", "7", "--foreground"], ["rework", "7", "--file", str(answer), "--by", "main"]):
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(argv, cfg=cfg, personas=personas)
            assert code == 0 and "a run is going" not in out.getvalue() and "REFUSE" not in out.getvalue(), argv
        assert state.load(cfg, "7")["stage"] == "rework"
    finally:
        release.set()
        child.join(30)


# --- AC 3: the guard ---------------------------------------------------------------------------------------------

def _append(path, text: str) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)


def test_google_key_in_reply_not_run(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    _append(machine.reply_path(st["steps"][1]), "\nA key: " + "AI" + "za" + "x" * 35 + "\n")
    steps = Steps(monkeypatch)
    r = third.review(cfg, personas, "7", st["pushed"])
    assert steps.calls == []
    assert r["status"] == "not run" and "google-key" in r["reason"] and r["classes"] == ["google-key"]


def test_openai_key_in_reply_not_run(tmp_path, monkeypatch):
    """an openai-key hit stops the review too."""
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    _append(machine.reply_path(st["steps"][1]), "\nA key: " + "sk-" + "proj-" + "y" * 24 + "\n")
    steps = Steps(monkeypatch)
    r = third.review(cfg, personas, "7", st["pushed"])
    assert steps.calls == []
    assert r["status"] == "not run" and "openai-key" in r["reason"] and r["classes"] == ["openai-key"]


def test_the_guard_reads_patterns_txt_only():
    """the Google lines live in scripts/patterns.txt; the second file is gone."""
    assert third.PATTERNS == ("patterns.txt",)
    assert not (ROOT / "scripts" / "patterns-google.txt").exists()


@pytest.mark.parametrize("piece", [
    "gh" + "p_" + "A" * 36,                      # github-token: patterns.txt
    "ya" + "29." + "b" * 24,                     # google-token: patterns-google.txt
    "GOC" + "SPX-" + "c" * 12,                   # google-secret
])
def test_a_credential_in_the_added_lines_not_run(tmp_path, monkeypatch, piece):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    work = Path(st["work"]["folder"])
    (work / "conf.txt").write_text(f"token = {piece}\n", encoding="utf-8")
    git(work, "add", "conf.txt")
    st["pushed"] = commit(work, "add the conf")
    state.save(cfg, st)
    steps = Steps(monkeypatch)
    r = third.review(cfg, personas, "7", st["pushed"])
    assert steps.calls == [] and r["status"] == "not run" and "the secret guard found" in r["reason"]


def test_user_path_in_spec_runs_recorded(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    _append(st["spec"]["path"], "\nSee " + "/ho" + "me/someone" + "/notes.\n")
    steps = Steps(monkeypatch)
    r = third.review(cfg, personas, "7", st["pushed"])
    assert len(steps.calls) == 1 and r["status"] == "done" and r["classes"] == ["user-path"]
    assert (Path(r["run_folder"]) / "guard.txt").is_file()  # never the guard.txt of the item folder


def test_a_clean_review_records_no_class(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    Steps(monkeypatch)
    assert third.review(cfg, personas, "7", st["pushed"])["classes"] == []


def test_a_scan_that_does_not_run_is_not_run(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    monkeypatch.setattr(third, "PATTERNS", ("no-such-patterns.txt",))
    steps = Steps(monkeypatch)
    r = third.review(cfg, personas, "7", st["pushed"])
    assert steps.calls == [] and r["status"] == "not run"


# --- AC 4: running, done, not run --------------------------------------------------------------------------------

def test_status_running_then_done(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    where = state.item_dir(cfg, "7") / "third" / st["pushed"][:7]
    during = []
    Steps(monkeypatch, plant=lambda snap: during.append(third.read(where)))
    third.review(cfg, personas, "7", st["pushed"])
    assert during[0]["status"] == "running" and during[0]["pid"] == os.getpid()
    assert during[0]["token"] == run.start_token(os.getpid()) and during[0]["start"]
    done = third.read(where)
    assert done["status"] == "done" and done["last_line"] == CR_CLEAN.splitlines()[-1]
    assert done["seconds"] == 12.5 and done["usd"] == 0.25 and "pid" not in done


def _no_role(personas):
    del personas["roles"]["third-reviewer"]


def _key_in_spec(st):
    _append(st["spec"]["path"], "\n" + "sk-" + "ant-" + "k" * 24 + "\n")


@pytest.mark.parametrize("case,kw,setup,reason", [
    ("FAILED", {"status": "FAILED"}, None, "FAILED: "),
    ("TIMEOUT", {"status": "TIMEOUT"}, None, "TIMEOUT: "),
    ("INVALID", {"status": "INVALID"}, None, "INVALID: "),
    ("UNAVAILABLE", {"status": "UNAVAILABLE"}, None, "UNAVAILABLE: "),
    ("unpriced", {"usd": "unpriced"}, None, "unpriced"),
    ("no runner", {}, "role", "no runner"),
    ("guard hit", {}, "key", "the secret guard found anthropic-key"),
])
def test_status_not_run_each(tmp_path, monkeypatch, case, kw, setup, reason):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    if setup == "role":
        _no_role(personas)
    elif setup == "key":
        _key_in_spec(st)
    Steps(monkeypatch, **kw)
    third.review(cfg, personas, "7", st["pushed"])
    r = third.read(state.item_dir(cfg, "7") / "third" / st["pushed"][:7])
    assert r["status"] == "not run" and r["reason"].startswith(reason), r


def test_dead_pid_reads_interrupted(tmp_path):
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    token = run.start_token(p.pid)
    state.write_json(tmp_path / "status.json", {"status": "running", "pid": p.pid, "token": token, "start": "x"})
    try:
        assert third.read(tmp_path)["status"] == "running"
    finally:
        p.kill()
        p.wait()
    r = third.read(tmp_path)
    assert (r["status"], r["reason"]) == ("not run", "interrupted")
    assert (tmp_path / "status.json").read_text(encoding="utf-8").count("running") == 1  # no reader writes


def test_a_spawn_that_fails_is_not_run(tmp_path, monkeypatch):
    cfg, personas, r = item(tmp_path, monkeypatch)

    def spawn(argv, log):
        raise OSError("no python")

    monkeypatch.setattr(run, "spawn", spawn)
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "ready"
    got = third.read(state.item_dir(cfg, "7") / "third" / st["pushed"][:7])
    assert got["status"] == "not run" and "did not start" in got["reason"]


# --- AC 5: the list and wb status --------------------------------------------------------------------------------

FINDINGS = "[High] wb/x.py:3 a finding <b>\n\nCODE-REVIEW: 1 findings (0 critical, 1 high, 0 medium, 0 low)"
BUG_LINE = "Check each against the code; file each valid one as a Bug."


def test_section_appended_done(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    _append(st["spec"]["path"], "\nSee " + "/ho" + "me/someone" + "/notes.\n")
    Steps(monkeypatch, line=FINDINGS.splitlines()[-1], text=FINDINGS)
    r = third.review(cfg, personas, "7", st["pushed"])
    text = (state.item_dir(cfg, "7") / "third-review.md").read_text(encoding="utf-8")
    for line in (f"## Third review of {st['pushed'][:7]}", f"- Head: {st['pushed']}", f"- Time: {r['end']}",
                 "- Status: done", f"- Last line: {FINDINGS.splitlines()[-1]}", f"- Run folder: {r['run_folder']}",
                 "- Guard classes: user-path", "- Seconds: 12.5, USD: 0.25 (list price)"):
        assert f"\n{line}\n" in f"\n{text}", line
    assert FINDINGS in text and BUG_LINE in text


def test_section_appended_not_run(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    Steps(monkeypatch, status="TIMEOUT")
    r = third.review(cfg, personas, "7", st["pushed"])
    _no_role(personas)
    third.review(cfg, personas, "7", st["pushed"])  # a second section: the list only grows
    text = (state.item_dir(cfg, "7") / "third-review.md").read_text(encoding="utf-8")
    assert text.count(f"## Third review of {st['pushed'][:7]}") == 2
    assert "- Status: not run\n" in text and "- Reason: TIMEOUT: the step ended TIMEOUT\n" in text
    assert "- Reason: no runner: the role map has no [roles.third-reviewer]\n" in text
    assert f"- Run folder: {r['run_folder']}\n" in text and "- Guard classes: none\n" in text
    assert "None: the review did not run." in text and text.count(BUG_LINE) == 2


def _status(cfg, personas) -> str:
    out = io.StringIO()
    with redirect_stdout(out):
        assert main(["status", "7"], cfg=cfg, personas=personas) == 0
    return out.getvalue()


def test_wb_status_prints_third_line(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    path = state.item_dir(cfg, "7") / "third-review.md"
    assert "third review" not in _status(cfg, personas)
    where = state.item_dir(cfg, "7") / "third" / st["pushed"][:7]
    state.write_json(where / "status.json", {"status": "running", "pid": os.getpid(),
                                             "token": run.start_token(os.getpid()), "start": "1", "head": st["pushed"]})
    assert f"  third review {st['pushed'][:7]}: running (list: {path})\n" in _status(cfg, personas)
    with pytest.raises(UsageError, match="is running"):  # a second run of the head never takes the snapshot
        third.review(cfg, personas, "7", st["pushed"])
    (where / "status.json").unlink()
    Steps(monkeypatch)
    third.review(cfg, personas, "7", st["pushed"])
    assert (f"  third review {st['pushed'][:7]}: done: {CR_CLEAN.splitlines()[-1]} (list: {path})\n"
            in _status(cfg, personas))
    _no_role(personas)
    third.review(cfg, personas, "7", st["pushed"])
    assert (f"  third review {st['pushed'][:7]}: not run: no runner: the role map has no [roles.third-reviewer]"
            f" (list: {path})\n" in _status(cfg, personas))


def test_the_status_lines_are_oldest_first(tmp_path):
    for sha7, began in (("bbbbbbb", "2026-11-02T00:00:00Z"), ("aaaaaaa", "2026-11-03T00:00:00Z")):
        state.write_json(tmp_path / "third" / sha7 / "status.json",
                         {"status": "not run", "reason": "x", "start": began, "head": sha7})
    (tmp_path / "third" / "ccccccc").mkdir()  # a child that has not written its status yet
    assert [r["head"] for r in third.runs(tmp_path)] == ["bbbbbbb", "aaaaaaa"]


def test_the_cli_runs_the_child(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    Steps(monkeypatch)
    out = io.StringIO()
    with redirect_stdout(out):
        assert main(["third-review", "7", "--head", st["pushed"]], cfg=cfg, personas=personas) == 0
    assert out.getvalue() == f"WB: THIRD REVIEW 7 {st['pushed'][:7]} done\n"
    with pytest.raises(SystemExit):
        main(["third-review", "7", "--head", st["pushed"][:7]], cfg=cfg, personas=personas)


# --- the repairs of the builder's code review --------------------------------------------------------------------

def test_the_work_folder_of_another_item_is_never_the_snapshot(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    other = snap_of(cfg, st)
    state.save(cfg, state.new(other.name))
    (other / "work.txt").parent.mkdir(parents=True)
    (other / "work.txt").write_text("uncommitted work\n", encoding="utf-8")
    Path(str(other) + ".step").mkdir()
    steps = Steps(monkeypatch)
    r = third.review(cfg, personas, "7", st["pushed"])
    assert steps.calls == [] and r["status"] == "not run" and f"work folder of item {other.name}" in r["reason"]
    assert (other / "work.txt").read_text(encoding="utf-8") == "uncommitted work\n"
    assert Path(str(other) + ".step").is_dir()


def test_the_leftovers_of_a_dead_child_go(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    token = run.start_token(dead.pid)
    dead.wait()
    old = "b" * 40
    state.write_json(state.item_dir(cfg, "7") / "third" / old[:7] / "status.json",
                     {"status": "running", "pid": dead.pid, "token": token, "start": "1", "head": old})
    snap = Path(cfg["work"]["home"]) / f"7-n{old[:7]}"
    token_copy = Path(str(snap) + ".step").joinpath("home", *SIGN_IN)
    token_copy.parent.mkdir(parents=True)
    token_copy.write_text("a sign-in copy", encoding="utf-8")
    (snap / "x").mkdir(parents=True)
    Steps(monkeypatch)
    assert third.review(cfg, personas, "7", st["pushed"])["status"] == "done"
    assert not snap.exists() and not Path(str(snap) + ".step").exists()


def test_a_run_that_is_not_done_keeps_its_reply(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    Steps(monkeypatch, usd="unpriced", line=FINDINGS.splitlines()[-1], text=FINDINGS)
    assert third.review(cfg, personas, "7", st["pushed"])["status"] == "not run"
    assert FINDINGS in (state.item_dir(cfg, "7") / "third-review.md").read_text(encoding="utf-8")


def test_each_cleanup_problem_is_recorded(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    Steps(monkeypatch)

    def stuck(path):
        raise UsageError(f"cannot delete the step folder {path}.")

    monkeypatch.setattr(machine, "clear_step_dir", stuck)
    r = third.review(cfg, personas, "7", st["pushed"])
    snap = snap_of(cfg, st)
    assert r["cleanup"] == [f"cannot delete the step folder {snap}.step.", f"cannot delete the step folder {snap}."]
    text = (state.item_dir(cfg, "7") / "third-review.md").read_text(encoding="utf-8")
    assert f"- Cleanup: {'; '.join(r['cleanup'])}\n" in text


def test_a_failed_record_of_a_failed_spawn_keeps_the_run_next(tmp_path, monkeypatch):
    cfg, personas, r = item(tmp_path, monkeypatch)

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(run, "spawn", fail)
    monkeypatch.setattr(third, "finish", fail)
    assert machine.run_next(cfg, personas, "7")["status"] == "ready"


# --- rework round 1: the Mediums of the second review ------------------------------------------------------------

LONG_ID = "a" * 64  # the longest item id: its snapshot name, <id>-n<sha7>, is no item id


def test_an_item_id_of_64_characters_ends_its_third_review(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch, item_id=LONG_ID)
    steps = Steps(monkeypatch)
    r = third.review(cfg, personas, LONG_ID, st["pushed"])
    assert r["status"] == "done" and len(steps.calls) == 1, r
    assert third.read(third.folder(cfg, LONG_ID, st["pushed"]))["status"] == "done"
    assert "## Third review of" in third.list_path(cfg, LONG_ID).read_text(encoding="utf-8")
    snap = Path(cfg["work"]["home"]) / f"{LONG_ID}-n{st['pushed'][:7]}"
    assert not snap.exists() and not Path(str(snap) + ".step").exists()


def test_the_leftovers_of_a_dead_child_of_a_long_id_go(tmp_path, monkeypatch):
    cfg, personas, st = ready_item(tmp_path, monkeypatch, item_id=LONG_ID)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    token = run.start_token(dead.pid)
    dead.wait()
    old = "b" * 40
    state.write_json(third.folder(cfg, LONG_ID, old) / "status.json",
                     {"status": "running", "pid": dead.pid, "token": token, "start": "1", "head": old})
    snap = Path(cfg["work"]["home"]) / f"{LONG_ID}-n{old[:7]}"
    (Path(str(snap) + ".step") / "home").mkdir(parents=True)
    (snap / "x").mkdir(parents=True)
    Steps(monkeypatch)
    assert third.review(cfg, personas, LONG_ID, st["pushed"])["status"] == "done"
    assert not snap.exists() and not Path(str(snap) + ".step").exists()


def test_an_error_before_the_review_ends_not_run(tmp_path, monkeypatch):
    """Every error of the child after its running status is inside the handler: never a stuck running."""
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    steps = Steps(monkeypatch)

    def broken(cfg, item_id):
        raise UsageError("state.json can not be read")

    monkeypatch.setattr(state, "load", broken)
    r = third.review(cfg, personas, "7", st["pushed"])
    assert steps.calls == [] and r["status"] == "not run" and "state.json can not be read" in r["reason"]
    assert third.read(third.folder(cfg, "7", st["pushed"]))["status"] == "not run"


def test_two_children_of_one_head_run_once(tmp_path, monkeypatch):
    """2 third-review commands for 1 head: exactly 1 runs; the other records not run and touches nothing."""
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    going, release = threading.Event(), threading.Event()
    steps = Steps(monkeypatch, plant=lambda snap: (going.set(), release.wait(30)))
    results = []
    first = threading.Thread(target=lambda: results.append(third.review(cfg, personas, "7", st["pushed"])))
    first.start()
    try:
        assert going.wait(30)
        r = third.review(cfg, personas, "7", st["pushed"])
        assert r["status"] == "not run" and r["reason"] == "another run holds this head", r
        assert snap_of(cfg, st).is_dir() and Path(str(snap_of(cfg, st)) + ".step").is_dir()  # the first's
        assert third.read(third.folder(cfg, "7", st["pushed"]))["status"] == "running"
    finally:
        release.set()
        first.join(30)
    assert len(steps.calls) == 1 and results[0]["status"] == "done"
    assert third.claim(third.folder(cfg, "7", st["pushed"])) is not None  # each end releases its claim
    text = third.list_path(cfg, "7").read_text(encoding="utf-8")
    assert "- Reason: another run holds this head\n" in text and "- Status: done\n" in text


def test_a_held_head_is_not_run_before_its_status_is_written(tmp_path, monkeypatch):
    """The claim, not the status file, keeps a second child out: the holder may not have written running yet."""
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    where = third.folder(cfg, "7", st["pushed"])
    where.mkdir(parents=True)
    held = third.claim(where)
    assert held is not None
    try:
        steps = Steps(monkeypatch)
        snap = snap_of(cfg, st)
        (snap / "in-use").mkdir(parents=True)
        r = third.review(cfg, personas, "7", st["pushed"])
        assert steps.calls == [] and r["reason"] == "another run holds this head"
        assert (snap / "in-use").is_dir() and not (where / "status.json").exists()
    finally:
        run._unlock(held)
    assert third.claim(where) is not None  # released: the next child runs


# --- rework round 2: the Medium of the second review -------------------------------------------------------------


def _dead_head(cfg, sha: str) -> Path:
    """An interrupted run of sha (its child died) with its snapshot and step home; the snapshot."""
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    token = run.start_token(dead.pid)
    dead.wait()
    state.write_json(third.folder(cfg, "7", sha) / "status.json",
                     {"status": "running", "pid": dead.pid, "token": token, "start": "1", "head": sha})
    snap = Path(cfg["work"]["home"]) / f"7-n{sha[:7]}"
    (Path(str(snap) + ".step") / "home").mkdir(parents=True)
    (snap / "x").mkdir(parents=True)
    return snap


def _kept(snap: Path) -> bool:
    return (snap / "x").is_dir() and (Path(str(snap) + ".step") / "home").is_dir()


def test_the_cleanup_skips_a_dead_head_that_a_restart_claimed(tmp_path, monkeypatch):
    """A manual restart of a dead head holds its claim, and has not written running yet: the clean-up of another
    child keeps that head's snapshot and step home, and removes only the other interrupted heads."""
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    restarted, other = _dead_head(cfg, "b" * 40), _dead_head(cfg, "c" * 40)
    held = third.claim(third.folder(cfg, "7", "b" * 40))
    assert held is not None
    try:
        Steps(monkeypatch)
        assert third.review(cfg, personas, "7", st["pushed"])["status"] == "done"
        assert _kept(restarted)
        assert not other.exists() and not Path(str(other) + ".step").exists()
    finally:
        run._unlock(held)


def test_the_cleanup_reads_each_dead_head_again_under_its_claim(tmp_path, monkeypatch):
    """A restart of a dead head between the pick and the deletion: the clean-up reads the status again while it
    holds the claim and keeps the head that runs again; the other interrupted head goes."""
    cfg, personas, st = ready_item(tmp_path, monkeypatch)
    restarted, other = _dead_head(cfg, "b" * 40), _dead_head(cfg, "c" * 40)
    pick = third.runs

    def restart_after_the_pick(item_dir):
        found = pick(item_dir)
        if any(r.get("reason") == "interrupted" for r in found):  # the pick of the clean-up
            state.write_json(third.folder(cfg, "7", "b" * 40) / "status.json",
                             {"status": "running", "pid": os.getpid(), "token": run.start_token(os.getpid()),
                              "start": "2", "head": "b" * 40})
        return found

    monkeypatch.setattr(third, "runs", restart_after_the_pick)
    Steps(monkeypatch)
    assert third.review(cfg, personas, "7", st["pushed"])["status"] == "done"
    assert _kept(restarted)
    assert not other.exists() and not Path(str(other) + ".step").exists()
    for sha in ("b" * 40, "c" * 40):  # the clean-up releases each claim that it takes
        fd = third.claim(third.folder(cfg, "7", sha))
        assert fd is not None
        run._unlock(fd)
