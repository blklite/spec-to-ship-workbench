"""`wb rework <id> --file <file> --by <main|owner>` starts 1 rework round of a ready
item: its refusals, and the move to rework/running with 1 save and no run."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest

import runner
from wb import events, gate, machine, push, run, state, tracker
from wb.cli import main
from wb_fakes import GIT_ENV, ORIGIN, git, make_cfg

SHA = "0123456789abcdef0123456789abcdef01234567"


def ready(cfg, item_id="w1", **fields) -> None:
    st = state.new(item_id)
    st.update(stage="delivery", status="ready", tier="Medium", limits={"usd": 100.0, "hours": 4.0, "rounds": 2},
              rounds_used=1, review_pass={"reviewer": 0}, answers=[str(state.item_dir(cfg, item_id) / "x.md")],
              **fields)
    state.save(cfg, st)
    tracker.make(cfg).create(item_id, "t", "In Review")


@pytest.fixture
def cfg(tmp_path):
    cfg, _ = make_cfg(tmp_path)
    ready(cfg)
    return cfg


@pytest.fixture
def answer(tmp_path):
    path = tmp_path / "answer.md"
    path.write_bytes(b"Repair the Medium finding in wb/cli.py.\n")
    return path


def rework(cfg, file, *, by="main", item_id="w1", cause=None) -> int:
    argv = ["rework", item_id, "--file", str(file), "--by", by]
    if cause is not None:
        argv += ["--cause", cause]
    try:
        return main(argv, cfg=cfg, personas={"roles": {}})
    except SystemExit as e:  # argparse
        return e.code


def files(cfg, item_id="w1") -> dict:
    folder = state.item_dir(cfg, item_id)
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*")
            if p.is_file() and p.suffix != ".flock"}  # the OS locks stay, as in wb answer and wb run-next


def edit(cfg, **fields) -> None:
    st = state.load(cfg, "w1")
    st.update(fields)
    state.save(cfg, st)


def refused(cfg, capsys, file, reason) -> None:
    before = files(cfg)
    assert rework(cfg, file) == 1
    assert capsys.readouterr().out == f"WB: REWORK REFUSE w1 - {reason}\n"
    assert files(cfg) == before  # state.json byte for byte, and no answers/


# AC 1: the refusals


def test_refuses_a_merged_item(cfg, capsys, answer):
    edit(cfg, records={"merge": {"sha": SHA, "time": "2026-11-20T00:00:00Z", "by": "main"}})
    refused(cfg, capsys, answer, f"item w1 is merged ({SHA})")


@pytest.mark.parametrize("stage,status", [("delivery", "waiting"), ("delivery", "running"), ("review", "ready"),
                                          ("rework", "waiting"), ("rework", "running")])
def test_refuses_an_item_that_is_not_ready_at_delivery(cfg, capsys, answer, stage, status):
    edit(cfg, stage=stage, status=status)
    refused(cfg, capsys, answer, f"item w1 is not ready (stage {stage}, status {status})")


def test_refuses_a_live_run(cfg, capsys, answer):
    lock = run.lock_path(cfg, "w1")
    lock.write_text(json.dumps({"pid": os.getpid(), "token": run.start_token(os.getpid())}), encoding="utf-8")
    refused(cfg, capsys, answer, f"a run is going (pid {os.getpid()})")


def test_refuses_at_the_round_limit(cfg, capsys, answer):
    edit(cfg, rounds_used=2)
    refused(cfg, capsys, answer, "2 of 2 rework rounds are used; raising limits.rounds is the owner's, with his go")


def test_refuses_a_missing_file_and_a_folder(cfg, capsys, tmp_path):
    refused(cfg, capsys, tmp_path / "nope.md", f"cannot read the answer {tmp_path / 'nope.md'}: No such file or"
                                               " directory")
    refused(cfg, capsys, tmp_path, f"cannot read the answer {tmp_path}: Is a directory")


def test_refuses_a_file_that_is_not_utf_8(cfg, capsys, answer):
    answer.write_bytes(b"Repair \xff it.\n")
    refused(cfg, capsys, answer, "the answer is not UTF-8")


@pytest.mark.parametrize("data", [b"", b" \n\t\r\n"])
def test_refuses_an_empty_or_blank_file(cfg, capsys, answer, data):
    answer.write_bytes(data)
    refused(cfg, capsys, answer, "the answer is empty")


def test_refuses_a_file_above_65536_bytes(cfg, capsys, answer):
    answer.write_bytes(b"x" * 65537)
    refused(cfg, capsys, answer, "the answer is above 65536 bytes")


def test_refuses_with_the_merge_check_first(cfg, capsys, answer):
    edit(cfg, records={"merge": {"sha": SHA}}, stage="rework", status="waiting", rounds_used=2)
    refused(cfg, capsys, answer, f"item w1 is merged ({SHA})")


def test_65536_bytes_passes(cfg, capsys, answer):
    answer.write_bytes(b"x" * 65536)
    assert rework(cfg, answer) == 0
    assert capsys.readouterr().out == "WB: REWORK OK w1 round 2\n"


def test_a_bad_id_or_a_missing_state_is_usage(cfg, capsys, answer):
    before = files(cfg)
    assert rework(cfg, answer, item_id="nope") == 2
    assert "wb: no state of item nope" in capsys.readouterr().err
    assert rework(cfg, answer, item_id="../w1") == 2
    assert "wb: bad item id '../w1'" in capsys.readouterr().err
    assert rework(cfg, answer, by="someone") == 2
    assert "REWORK" not in capsys.readouterr().out
    assert not state.item_dir(cfg, "nope").exists() and files(cfg) == before


# AC 2: the move


def test_rework_moves_a_ready_item(cfg, capsys, answer):
    old = state.load(cfg, "w1")
    assert rework(cfg, answer, by="owner") == 0
    assert capsys.readouterr().out == "WB: REWORK OK w1 round 2\n"
    st = state.load(cfg, "w1")
    dest = state.item_dir(cfg, "w1") / "answers" / "002.md"
    assert dest.read_bytes() == answer.read_bytes()
    time = st["records"]["answers"][0]["time"]
    assert st["records"]["reworks"][0].pop("time") == time
    assert st == {**old, "stage": "rework", "status": "running", "question": None, "review_pass": {},
                  "answers": old["answers"] + [str(dest)],
                  "records": {"answers": [{"file": "002.md", "case": None, "time": time, "by": "owner"}],
                              "reworks": [{"round": 2, "answer": "002.md", "by": "owner"}]}}


def test_rework_saves_once(cfg, capsys, answer, monkeypatch):
    saved = []
    real = state.save
    monkeypatch.setattr(state, "save", lambda c, st: (saved.append((st["stage"], st["status"])), real(c, st)))
    assert rework(cfg, answer) == 0
    assert saved == [("rework", "running")]


def test_rework_holds_the_answer_lock(cfg, capsys, answer, monkeypatch):
    held = []
    real = state.answer_lock

    def lock(c, item_id):
        held.append(item_id)
        return real(c, item_id)

    monkeypatch.setattr(state, "answer_lock", lock)
    assert rework(cfg, answer) == 0
    assert held == ["w1"]


def test_rework_holds_the_run_lock_to_the_save(cfg, capsys, answer, monkeypatch):
    seen = []
    real = machine.store
    monkeypatch.setattr(machine, "store", lambda c, st, data, by="owner": (seen.append(run.holder(run.lock_path(c, "w1"))),
                                                                           real(c, st, data, by)))
    assert rework(cfg, answer) == 0
    assert seen == [os.getpid()] and run.holder(run.lock_path(cfg, "w1")) is None


def test_rework_starts_nothing(cfg, capsys, answer, monkeypatch):
    spawned = []
    monkeypatch.setattr(run, "spawn", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr(machine, "run_next", lambda *a, **k: spawned.append(a))
    log = state.home(cfg) / events.FILE
    log.write_text("", encoding="utf-8")
    before = files(cfg)["tracker.json"]
    assert rework(cfg, answer) == 0
    assert spawned == []
    ev = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert [(x["kind"], x["item"], x["by"], x["round"]) for x in ev] == [("rework", "w1", "main", 2)]
    assert files(cfg)["tracker.json"] == before
    assert not run.log_path(cfg, "w1").exists()


# gate-conflict rework fetches origin/<base> and uses no round


@pytest.fixture
def gate_item(tmp_path, monkeypatch):
    """A built ready item with a local bare origin (push.GITHUB), SSH origin URL, push token and runner.ROOT."""
    cfg, _ = make_cfg(tmp_path)
    remote = tmp_path / "remote" / "example" / "widget.git"
    remote.mkdir(parents=True)
    git(remote, "init", "-q", "--bare", "-b", "main")
    dev = tmp_path / "dev"
    dev.mkdir()
    git(dev, "init", "-q", "-b", "main")
    git(dev, "remote", "add", "origin", str(remote))
    (dev / "f.txt").write_text("base\n", encoding="utf-8")
    git(dev, "add", "f.txt")
    git(dev, "commit", "-q", "-m", "base")
    git(dev, "push", "-q", "origin", "main")
    base_sha = git(dev, "rev-parse", "HEAD")

    root = tmp_path / "runner"
    git(tmp_path, "clone", "-q", str(remote), str(root))
    git(root, "remote", "set-url", "origin", ORIGIN)
    monkeypatch.setattr(runner, "ROOT", root)
    monkeypatch.setattr(push, "GITHUB", (tmp_path / "remote").as_posix())

    token = "wbtest" + uuid.uuid4().hex  # built at run time: no file holds it
    tf = tmp_path / "secrets" / "push-token"
    tf.parent.mkdir()
    tf.write_text(token + "\n", encoding="utf-8")
    os.chmod(tf, 0o600)
    cfg["delivery"]["push_token_file"] = str(tf)

    work = Path(cfg["work"]["home"]) / "w1"
    work.parent.mkdir(parents=True)
    git(tmp_path, "clone", "-q", str(remote), str(work))
    git(work, "config", "user.name", GIT_ENV["GIT_AUTHOR_NAME"])
    git(work, "config", "user.email", GIT_ENV["GIT_AUTHOR_EMAIL"])
    ssh_origin = "git" + "@" + "github.com:example/widget.git"  # built at run time: secret-scan email pattern
    git(work, "remote", "set-url", "origin", ssh_origin)
    git(work, "checkout", "-q", "-b", "feature/w1")
    (work / "f.txt").write_text("branch\n", encoding="utf-8")
    git(work, "add", "f.txt")
    git(work, "commit", "-q", "-m", "feat: branch")
    pushed = git(work, "rev-parse", "HEAD")
    git(work, "push", "-q", str(remote), f"{pushed}:refs/heads/feature/w1")

    ready(cfg, title="Item w1",
          work={"folder": str(work), "branch": "feature/w1", "base": "main", "repo": None, "url": None},
          remote={"url": ssh_origin, "base_sha": base_sha}, pushed=pushed,
          steps=[{"n": 1, "stage": "build", "role": "builder", "status": "OK", "head_after": pushed}])

    def move_origin(text: str = "origin\n") -> str:
        (dev / "f.txt").write_text(text, encoding="utf-8")
        git(dev, "add", "f.txt")
        git(dev, "commit", "-q", "-m", "main: move")
        git(dev, "push", "-q", "origin", "main")
        return git(dev, "rev-parse", "HEAD")

    return {"cfg": cfg, "remote": remote, "work": work, "root": root, "tmp": tmp_path, "token": token,
            "b64": base64.b64encode(f"x-access-token:{token}".encode()).decode(), "pushed": pushed,
            "base": base_sha, "move_origin": move_origin}


def test_a_gate_rework_fetches_the_new_base(gate_item, answer, capsys, monkeypatch):
    """AC 1 & AC 7: --cause gate fetches origin/<base> into the work folder without touching runner.ROOT,
    so offline `git merge origin/<base>` sees the new base and plain push.publish still works."""
    cfg, work, root = gate_item["cfg"], gate_item["work"], gate_item["root"]
    runner_before = (git(root, "rev-parse", "HEAD"), git(root, "for-each-ref"))
    new_base = gate_item["move_origin"]("origin change\n")
    assert git(work, "rev-parse", "refs/remotes/origin/main") != new_base

    assert rework(cfg, answer, cause="gate") == 0
    assert capsys.readouterr().out == "WB: REWORK OK w1 round 2\n"
    assert git(work, "rev-parse", "refs/remotes/origin/main") == new_base
    assert (git(root, "rev-parse", "HEAD"), git(root, "for-each-ref")) == runner_before

    # offline merge with no remote configured runs and sees the new base commit (conflicts on f.txt)
    git(work, "config", "--remove-section", "remote.origin")
    assert git(work, "remote") == ""
    r = subprocess.run(["git", "merge", "origin/main"], cwd=work, capture_output=True, text=True,
                       env={**os.environ, **GIT_ENV})
    assert r.returncode != 0 and "CONFLICT" in r.stdout + r.stderr
    text = (work / "f.txt").read_text(encoding="utf-8")
    assert "<<<<<<<" in text and "origin change" in text

    # after resolving the conflict, plain push.publish (no force push) updates the remote branch
    (work / "f.txt").write_text("resolved\n", encoding="utf-8")
    git(work, "add", "f.txt")
    git(work, "commit", "-q", "-m", "merge origin/main")
    merged = git(work, "rev-parse", "HEAD")
    monkeypatch.setattr(push, "api", lambda *a, **k: [{"number": 1, "base": {"ref": "main"}}])
    push.publish(cfg, state.load(cfg, "w1"), merged, "t", "b")
    assert git(gate_item["remote"], "rev-parse", "refs/heads/feature/w1") == merged


def test_no_token_reaches_the_work_folder_or_its_git_env(gate_item, answer, monkeypatch):
    """AC 3: no token or extraHeader in work/.git or in the environment of any work-folder git call."""
    for key in list(os.environ):
        if key.startswith("GIT_CONFIG_"):
            monkeypatch.delenv(key, raising=False)
    gate_item["move_origin"]("origin change\n")
    calls = []
    real_run = subprocess.run

    def spy(*args, **kwargs):
        calls.append((kwargs.get("cwd"), kwargs.get("env"), args[0] if args else kwargs.get("args")))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    assert rework(gate_item["cfg"], answer, cause="gate") == 0

    work_resolved = gate_item["work"].resolve()
    token, b64 = gate_item["token"], gate_item["b64"]
    work_calls = [(cwd, env, argv) for cwd, env, argv in calls
                  if cwd is not None and Path(cwd).resolve() == work_resolved]
    assert work_calls
    for _, env, _ in work_calls:
        if env is not None:
            assert not any(k.startswith("GIT_CONFIG_") for k in env)
            assert all(token not in str(v) and b64 not in str(v) for v in env.values())

    temp_fetch = [Path(cwd) for cwd, env, _ in calls
                  if cwd is not None and env is not None and any(k.startswith("GIT_CONFIG_") for k in env)]
    assert temp_fetch and all(not p.exists() for p in temp_fetch)

    for path in (gate_item["work"] / ".git").rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            assert token.encode() not in data, path
            assert b64.encode() not in data, path
            assert b"extraheader" not in data.lower(), path


@pytest.mark.parametrize("case", ["no_origin_url", "missing_origin_repo", "missing_token_file", "bad_url", "timeout",
                                  "unsafe_work_git"])
def test_a_failed_fetch_refuses_with_no_save_and_no_token_leak(gate_item, answer, capsys, monkeypatch, case):
    """AC 2: missing origin, missing token, bad URL, timeout or unsafe git refuses with exit 1, no save, no token."""
    cfg, token, b64 = gate_item["cfg"], gate_item["token"], gate_item["b64"]
    if case == "no_origin_url":
        edit(cfg, remote={})
    elif case == "missing_origin_repo":
        monkeypatch.setattr(push, "GITHUB", (gate_item["tmp"] / "gone" / token).as_posix())
    elif case == "missing_token_file":
        cfg["delivery"]["push_token_file"] = str(gate_item["tmp"] / "no-such-token")
    elif case == "bad_url":
        edit(cfg, remote={"url": "https://example.invalid/owner/repo.git", "base_sha": gate_item["base"]})
    elif case == "timeout":
        def boom(*args, **kwargs):
            raise subprocess.TimeoutExpired(["git", "fetch", f"https://x:{token}@example.invalid"], 600)
        monkeypatch.setattr(gate, "git", boom)
    elif case == "unsafe_work_git":
        git(gate_item["work"], "config", "--local", "wb.extra", "1")

    before = files(cfg)
    assert rework(cfg, answer, cause="gate") == 1
    out, err = capsys.readouterr()
    assert out.startswith("WB: REWORK REFUSE w1 - the fetch of origin/main failed: "), out
    if case == "timeout":
        assert out == "WB: REWORK REFUSE w1 - the fetch of origin/main failed: timed out after 600 s\n"
    if case == "missing_origin_repo":
        assert "***" in out
    assert token not in out + err and b64 not in out + err
    assert files(cfg) == before


def _done_rework(cfg, work, monkeypatch, st):
    """Run machine.advance on a rework step ending DONE after 1 new commit, with push.publish stubbed."""
    (work / "fix.txt").write_text("resolved\n", encoding="utf-8")
    git(work, "add", "fix.txt")
    git(work, "commit", "-q", "-m", "fix: resolve conflict")
    head = git(work, "rev-parse", "HEAD")
    monkeypatch.setattr(push, "publish", lambda *a, **k: None)
    step = {"n": 2, "stage": "rework", "role": "rework", "run_folder": str(state.item_dir(cfg, "w1") / "runs" / "002"),
            "status": "OK", "last_line": "REWORK: DONE", "head_after": head, "outcome": {"verdict": "DONE"}}
    machine.advance(cfg, tracker.make(cfg), st, "rework", step)


def test_free_round_after_gate_conflict_skips_limit_and_counts_no_round(gate_item, answer, capsys, monkeypatch):
    """AC 4: at the round limit after a gate CONFLICT of the pushed head, --cause gate is free and DONE adds 0."""
    cfg, work, pushed = gate_item["cfg"], gate_item["work"], gate_item["pushed"]
    edit(cfg, rounds_used=2, records={"gate_last": {"head": pushed, "result": "conflict"}})
    new_base = gate_item["move_origin"]("origin change\n")
    log = state.home(cfg) / events.FILE
    log.write_text("", encoding="utf-8")

    assert rework(cfg, answer, cause="gate") == 0
    assert capsys.readouterr().out == "WB: REWORK OK w1 free round (gate conflict), rounds used 2 of 2\n"

    st = state.load(cfg, "w1")
    assert (st["stage"], st["status"], st["rounds_used"]) == ("rework", "running", 2)
    assert st["records"]["free_round"] is True
    rec = dict(st["records"]["reworks"][-1])
    assert rec.pop("time") == st["records"]["answers"][-1]["time"]
    assert rec == {"round": 2, "answer": "002.md", "by": "main", "cause": "gate", "free": True}

    (ev,) = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if json.loads(x)["kind"] == "rework"]
    assert {k: ev[k] for k in ("by", "round", "cause", "free", "base")} == {
        "by": "main", "round": 2, "cause": "gate", "free": True, "base": new_base}

    # a BLOCKED rework step keeps free_round until a DONE step clears it
    blocked = {"n": 2, "stage": "rework", "role": "rework", "run_folder": None, "status": "OK",
               "last_line": "REWORK: BLOCKED - need input", "head_after": pushed, "outcome": {"verdict": "BLOCKED"}}
    machine.advance(cfg, tracker.make(cfg), st, "rework", blocked)
    assert st["status"] == "waiting" and st["records"]["free_round"] is True and st["rounds_used"] == 2

    st.update(status="running", question=None)
    _done_rework(cfg, work, monkeypatch, st)
    assert (st["stage"], st["status"], st["rounds_used"]) == ("review", "running", 2)
    assert "free_round" not in st["records"]


@pytest.mark.parametrize("gate_last, cause, expect_fetch", [
    ("fail", "gate", True),
    ("pass", "gate", True),
    ("other_conflict", "gate", True),
    (None, "gate", True),
    ("conflict", "reviewer", False),
    ("conflict", None, False),
])
def test_non_free_rework_keeps_round_limit_and_counts_one(gate_item, answer, capsys, monkeypatch,
                                                          gate_last, cause, expect_fetch):
    """AC 5: FAIL, PASS, conflict of another head, no gate_last, or non-gate cause is not free."""
    cfg, work, pushed = gate_item["cfg"], gate_item["work"], gate_item["pushed"]
    rec = {}
    if gate_last == "other_conflict":
        rec["gate_last"] = {"head": "a" * 40, "result": "conflict"}
    elif gate_last is not None:
        rec["gate_last"] = {"head": pushed, "result": gate_last}

    # At the round limit: refuses before any fetch
    edit(cfg, rounds_used=2, records=dict(rec))
    fetched = []
    real_refresh = gate.refresh_base
    monkeypatch.setattr(gate, "refresh_base", lambda c, s: fetched.append(1) or real_refresh(c, s))
    before = files(cfg)
    assert rework(cfg, answer, cause=cause) == 1
    assert capsys.readouterr().out == ("WB: REWORK REFUSE w1 - 2 of 2 rework rounds are used; raising limits.rounds is"
                                       " the owner's, with his go\n")
    assert files(cfg) == before and fetched == []

    # Under the round limit: fetches only on --cause gate, keeps counted record/event/OK line, DONE adds 1
    edit(cfg, rounds_used=1, records=dict(rec))
    new_base = gate_item["move_origin"]("origin change\n")
    log = state.home(cfg) / events.FILE
    log.write_text("", encoding="utf-8")
    assert rework(cfg, answer, cause=cause) == 0
    assert capsys.readouterr().out == "WB: REWORK OK w1 round 2\n"
    st = state.load(cfg, "w1")
    assert "free_round" not in st["records"]
    entry = st["records"]["reworks"][-1]
    assert set(entry) == {"round", "time", "answer", "by"} and entry["round"] == 2
    (ev,) = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if json.loads(x)["kind"] == "rework"]
    assert ev["round"] == 2 and "free" not in ev and "base" not in ev
    assert (git(work, "rev-parse", "refs/remotes/origin/main") == new_base) is expect_fetch
    _done_rework(cfg, work, monkeypatch, st)
    assert (st["stage"], st["rounds_used"]) == ("review", 2)


def test_docs_state_gate_rework_fetch_and_free_round():
    """Decided 6: rework row and event lists in wb/README.md, wb/events.py and wb/cli.py."""
    from conftest import ROOT
    from wb import cli

    readme = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    row = next(line for line in readme.splitlines() if line.startswith("| `rework` |"))
    for need in ("origin/<base>", "the fetch of origin/<base> failed:", "timed out after 600 s",
                 "free round (gate conflict), rounds used <u> of <limit>", "`records.gate_last`",
                 "`records.free_round`"):
        assert need in row, need
    expected = "rework (by, round, cause), and free and base on a free round"
    for text in (events.__doc__, cli.__doc__, readme):
        assert expected in " ".join(text.split()).replace("`", "")


# (the owner answer 001): the 3 findings of the second review


def test_a_new_intake_clears_a_stale_free_round(gate_item, answer, capsys, monkeypatch):
    """Finding 1: a free rework that waits, then a new intake, then an automatic rework that ends DONE counts 1."""
    from wb import intake
    from wb_fakes import SPEC

    cfg, work, pushed = gate_item["cfg"], gate_item["work"], gate_item["pushed"]
    edit(cfg, rounds_used=1, records={"gate_last": {"head": pushed, "result": "conflict"}})
    assert rework(cfg, answer, cause="gate") == 0
    capsys.readouterr()
    st = state.load(cfg, "w1")
    blocked = {"n": 2, "stage": "rework", "role": "rework", "run_folder": None, "status": "OK",
               "last_line": "REWORK: BLOCKED - need input", "head_after": pushed, "outcome": {"verdict": "BLOCKED"}}
    machine.advance(cfg, tracker.make(cfg), st, "rework", blocked)
    state.save(cfg, st)
    assert st["status"] == "waiting" and st["records"]["free_round"] is True

    assert intake.intake(cfg, str(SPEC), "w1") == []
    st = state.load(cfg, "w1")
    assert st["stage"] == "spec-check" and "free_round" not in st["records"]

    st.update(stage="review", status="running", review_pass={"reviewer": 1, "second-reviewer": 0})
    machine._finish_review(cfg, tracker.make(cfg), st, None)  # the automatic rework: no records.reworks entry
    assert (st["stage"], st["rounds_used"]) == ("rework", 1)
    _done_rework(cfg, work, monkeypatch, st)
    assert (st["stage"], st["rounds_used"]) == ("review", 2)


@pytest.mark.parametrize("where", ["temp_clone", "check_git"])
def test_an_os_error_in_the_fetch_refuses_with_no_save(gate_item, answer, capsys, monkeypatch, where):
    """Finding 2: an OSError of the temp clone (a full temp file system), or of a git call before the token is
    read, refuses, cleaned of the token, no save."""
    import tempfile

    from wb import guard

    cfg, token = gate_item["cfg"], gate_item["token"]

    def full(*args, **kwargs):
        # check_git runs before the token is read: the token can be only in a file name, which never shows
        raise OSError(28, "No space left on device" + (f" {token}" if where == "temp_clone" else ""), f"/tmp/{token}")

    monkeypatch.setattr(tempfile if where == "temp_clone" else guard,
                        "TemporaryDirectory" if where == "temp_clone" else "check_git", full)
    before = files(cfg)
    assert rework(cfg, answer, cause="gate") == 1
    out, err = capsys.readouterr()
    assert out.startswith("WB: REWORK REFUSE w1 - the fetch of origin/main failed: "), out
    assert "No space left on device" in out
    assert token not in out + err and gate_item["b64"] not in out + err
    assert files(cfg) == before


@pytest.mark.parametrize("missing", ["no_key", "null"])
def test_a_missing_base_refuses_with_no_traceback(gate_item, answer, capsys, missing):
    """Finding 3: a work record with no base key or a null base gives the refusal line with origin/<base>."""
    cfg = gate_item["cfg"]
    work = dict(state.load(cfg, "w1")["work"])
    if missing == "no_key":
        del work["base"]
    else:
        work["base"] = None
    edit(cfg, work=work)
    before = files(cfg)
    assert rework(cfg, answer, cause="gate") == 1
    assert capsys.readouterr().out == ("WB: REWORK REFUSE w1 - the fetch of origin/<base> failed: no work folder or"
                                       " base branch is recorded for the item\n")
    assert files(cfg) == before


# the findings of the review (step 6) and the second review (step 7)


def _rework_step(cfg, head):
    return {"n": 2, "stage": "rework", "role": "rework", "run_folder": str(state.item_dir(cfg, "w1") / "runs" / "002"),
            "status": "OK", "last_line": "REWORK: DONE", "head_after": head, "outcome": {"verdict": "DONE"}}


def test_a_keep_ours_merge_resolution_is_committed_and_pushed(gate_item, answer, capsys, monkeypatch):
    """High (second review): a conflict resolved to the branch's own tree leaves the index equal to HEAD with
    MERGE_HEAD set; the commit after the rework still makes the merge commit, and that commit is pushed."""
    cfg, work, pushed = gate_item["cfg"], gate_item["work"], gate_item["pushed"]
    edit(cfg, records={"gate_last": {"head": pushed, "result": "conflict"}})
    new_base = gate_item["move_origin"]("origin change\n")
    assert rework(cfg, answer, cause="gate") == 0
    capsys.readouterr()

    r = subprocess.run(["git", "merge", "origin/main"], cwd=work, capture_output=True, text=True,
                       env={**os.environ, **GIT_ENV})
    assert r.returncode != 0 and "CONFLICT" in r.stdout + r.stderr
    (work / "f.txt").write_text("branch\n", encoding="utf-8")  # keep ours: the tree of HEAD
    git(work, "add", "f.txt")
    sent = []
    monkeypatch.setattr(push, "publish", lambda c, s, sha, *a: sent.append(sha))
    st = state.load(cfg, "w1")
    machine.advance(cfg, tracker.make(cfg), st, "rework", _rework_step(cfg, pushed))

    head = git(work, "rev-parse", "HEAD")
    assert git(work, "rev-parse", "HEAD^@").split() == [pushed, new_base]
    assert not (work / ".git" / "MERGE_HEAD").exists()
    assert sent == [head] and st["pushed"] == head and st["stage"] == "review"


def test_a_token_file_that_is_not_utf_8_refuses_with_no_save(gate_item, answer, capsys):
    """Medium (second review): a push token file with invalid UTF-8 refuses, with a fixed text and no content."""
    cfg, token = gate_item["cfg"], gate_item["token"]
    Path(cfg["delivery"]["push_token_file"]).write_bytes(b"\xff" + token.encode() + b"\n")
    before = files(cfg)
    assert rework(cfg, answer, cause="gate") == 1
    out, err = capsys.readouterr()
    assert out == "WB: REWORK REFUSE w1 - the fetch of origin/main failed: the push token file is not UTF-8\n"
    assert token not in out + err
    assert files(cfg) == before


def test_a_free_round_is_used_once(gate_item, answer, capsys, monkeypatch):
    """Medium (review): a free rework that ends DONE with no new commit consumes records.gate_last, so a second
    --cause gate with no new gate run is counted and holds the round limit."""
    cfg, pushed = gate_item["cfg"], gate_item["pushed"]
    edit(cfg, rounds_used=2, records={"gate_last": {"head": pushed, "result": "conflict"}})
    assert rework(cfg, answer, cause="gate") == 0
    capsys.readouterr()
    monkeypatch.setattr(push, "publish", lambda *a, **k: None)
    st = state.load(cfg, "w1")
    machine.advance(cfg, tracker.make(cfg), st, "rework", _rework_step(cfg, pushed))  # DONE, nothing to commit
    assert (st["stage"], st["rounds_used"], st["pushed"]) == ("review", 2, pushed)
    assert "gate_last" not in st["records"] and "free_round" not in st["records"]

    st.update(stage="delivery", status="ready", question=None)
    state.save(cfg, st)
    before = files(cfg)
    assert rework(cfg, answer, cause="gate") == 1
    assert capsys.readouterr().out == ("WB: REWORK REFUSE w1 - 2 of 2 rework rounds are used; raising limits.rounds is"
                                       " the owner's, with his go\n")
    assert files(cfg) == before
