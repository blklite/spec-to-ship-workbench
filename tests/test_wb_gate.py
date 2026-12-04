"""`wb gate <id>`, the gate of a ready item on each test host, recorded.

The item is the ready item of test_wb_deliver (a local bare repo as push.GITHUB, the token fake); the bare repo
gets a `main`. Fake `ssh` and `scp` on PATH log their argv and replay the canned output of each host; scp keeps a
copy of the bundle. No test calls the network, ssh or a real host.
"""

from __future__ import annotations

import json
import os
import sys
import tomllib
from pathlib import Path

import pytest

from conftest import ROOT
from test_wb_deliver import Item
from wb import cli, gate, state
from wb_fakes import git

FAKE_SSH = '''import json, os, shutil, sys
from pathlib import Path
here = Path(__file__).resolve().parent.parent
tool, args = Path(sys.argv[0]).name, sys.argv[1:]
while args and args[0].startswith("-"):
    args = args[2:] if args[0] == "-o" else args[1:]
with (here / "ssh-calls.jsonl").open("a", encoding="utf-8") as f:
    f.write(json.dumps({"tool": tool, "argv": args}) + "\\n")
if tool == "scp":
    host = args[1].split(":")[0]
    shutil.copy(args[0], here / (host + ".bundle"))
    part = "scp"
else:
    host, command = args[0], args[1]
    part = "suite" if ("pytest" in command or "npm test" in command) else "setup"
plan = here / "plans" / host / part
out, code, pause = plan.with_suffix(".out"), plan.with_suffix(".code"), plan.with_suffix(".sleep")
if plan.with_suffix(".before").exists():  # the output written before the pause
    sys.stdout.write(plan.with_suffix(".before").read_text(encoding="utf-8"))
    sys.stdout.flush()
if pause.exists():
    import time
    time.sleep(float(pause.read_text()))
sys.stdout.write(out.read_text(encoding="utf-8") if out.exists() else "")
sys.exit(int(code.read_text()) if code.exists() else 0)
'''

PASS_PY = "....\n4 passed in 0.12s\n"


class Gate(Item):
    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path, monkeypatch)
        git(self.work, "push", "-q", str(self.remote), f"{self.state()['remote']['base_sha']}:refs/heads/main")
        self.cfg["gate"] = {"hosts": ["h1", "h2"], "command_seconds": 60, "default": {"kind": "python"}}
        bin_ = tmp_path / "gatefakes" / "bin"
        bin_.mkdir(parents=True)
        for tool in ("ssh", "scp"):
            (bin_ / tool).write_text(f"#!{sys.executable}\n" + FAKE_SSH, encoding="utf-8")
            os.chmod(bin_ / tool, 0o755)
        monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
        self.gfakes = bin_.parent
        for h in ("h1", "h2"):
            self.host(h, suite=PASS_PY)

    def host(self, name: str, **parts) -> None:
        """parts: <part>=output text or (output text, exit code), part in scp, setup, suite."""
        folder = self.gfakes / "plans" / name
        folder.mkdir(parents=True, exist_ok=True)
        for part, value in parts.items():
            text, code = value if isinstance(value, tuple) else (value, 0)
            (folder / f"{part}.out").write_text(text, encoding="utf-8")
            (folder / f"{part}.code").write_text(str(code), encoding="utf-8")

    def ssh_calls(self) -> list[dict]:
        path = self.gfakes / "ssh-calls.jsonl"
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def new_head(self, name: str, text: str) -> str:
        """A commit of 1 file at the work folder, pushed: the new last head of the item."""
        (self.work / name).write_text(text, encoding="utf-8")
        git(self.work, "add", name)
        git(self.work, "commit", "-q", "-m", f"feat: {name}")
        head = git(self.work, "rev-parse", "HEAD")
        git(self.work, "push", "-q", "-f", str(self.remote), f"{head}:refs/heads/feature/7")
        st = self.state()
        for s in st["steps"]:
            s["head_after"] = head
        st["pushed"] = head
        state.save(self.cfg, st)
        self.head = head
        return head

    def move_main(self, name: str, text: str) -> str:
        """1 commit on main of the bare origin, from a clone of its own."""
        other = self.tmp / "other"
        git(self.tmp, "clone", "-q", "-b", "main", str(self.remote), str(other))
        (other / name).write_text(text, encoding="utf-8")
        git(other, "add", name)
        git(other, "commit", "-q", "-m", f"main: {name}")
        git(other, "push", "-q", "origin", "main")
        return git(other, "rev-parse", "HEAD")

    def run(self) -> str:
        return gate.gate(self.cfg, "7")

    def gates(self) -> list[dict] | None:
        return self.state()["records"].get("gates")

    def events(self, kind: str) -> list[dict]:
        path = state.home(self.cfg) / "events.jsonl"
        rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
        return [r for r in rows if r["kind"] == kind]

    def out_dir(self) -> Path:
        return state.item_dir(self.cfg, "7") / "gate" / self.head


@pytest.fixture
def g(tmp_path, monkeypatch):
    return Gate(tmp_path, monkeypatch)


def snapshot(folder: Path) -> list[str]:
    return [git(folder, *a) for a in (("rev-parse", "HEAD"), ("for-each-ref",), ("branch", "--show-current"),
                                      ("status", "--porcelain"), ("config", "--local", "--list"))]


# AC 1: the test merge


def test_a_moved_base_is_merged_in_a_temp_clone_and_the_work_folder_is_unchanged(g):
    head = g.new_head("a.txt", "the item\n")
    main = g.move_main("b.txt", "the base\n")
    work, origin = snapshot(g.work), git(g.remote, "for-each-ref")
    assert g.run() == f"PASS {head} base={main} passed=8"
    assert snapshot(g.work) == work and git(g.remote, "for-each-ref") == origin
    assert g.gates()[-1]["base"] == main and g.gates()[-1]["head"] == head
    check = g.tmp / "check"
    git(g.tmp, "clone", "-q", "-b", "gate", str(g.gfakes / "h1.bundle"), str(check))
    parents = git(check, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    assert parents == [head, main]
    assert (check / "a.txt").is_file() and (check / "b.txt").is_file()


def test_a_base_that_did_not_move_still_records_its_sha(g):
    base = g.state()["remote"]["base_sha"]
    assert g.run() == f"PASS {g.head} base={base} passed=8"
    assert g.gates()[-1]["base"] == base


def test_a_conflict_ends_with_conflict_and_the_files_and_no_record(g):
    g.new_head("a.txt", "the item\n")
    g.move_main("a.txt", "the base\n")
    work = snapshot(g.work)
    assert g.run() == "CONFLICT a.txt"
    assert g.gates() is None and g.ssh_calls() == [] and g.events("stop") == []
    assert snapshot(g.work) == work


def test_a_manual_record_gate_has_no_base_key(g):
    assert cli.main(["record", "7", "gate", "--host-passed", "1", "--host-failed", "0", "--review",
                     "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)", "--reviewer", "CLOSE",
                     "--mutants", "1/1"], cfg=g.cfg, personas=g.personas) == 0
    assert "base" not in g.gates()[-1]


@pytest.mark.parametrize("result", ["conflict", "fail", "pass"])
def test_gate_sets_gate_last_for_conflict_fail_and_pass(g, result):
    """CONFLICT, FAIL and PASS each set records.gate_last."""
    if result == "conflict":
        g.new_head("a.txt", "the item\n")
        g.move_main("a.txt", "the base\n")
        assert g.run() == "CONFLICT a.txt"
    elif result == "fail":
        g.host("h1", suite=("F\n=== short test summary info ===\nFAILED tests/a.py::x\n1 failed in 0.1s\n", 1))
        assert g.run().startswith("FAIL ")
    else:
        assert g.run().startswith("PASS ")
    assert g.state()["records"]["gate_last"] == {"head": g.head, "result": result}


def test_stop_and_manual_record_gate_do_not_set_gate_last(g):
    """STOP and manual `wb record gate` do not set records.gate_last."""
    g.cfg["gate"]["hosts"] = []
    assert g.run().startswith("STOP ")
    assert "gate_last" not in g.state()["records"]
    assert cli.main(["record", "7", "gate", "--host-passed", "1", "--host-failed", "0", "--review",
                     "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)", "--reviewer", "CLOSE",
                     "--mutants", "1/1"], cfg=g.cfg, personas=g.personas) == 0
    assert "gate_last" not in g.state()["records"]


# AC 2: the suite and the counts


def test_python_counts_are_summed_over_2_hosts(g):
    g.host("h1", suite="..\n= 3 passed, 2 skipped, 1 xfailed in 1.5s =\n")
    g.host("h2", suite="10 passed, 1 xpassed in 3.0s\n")
    assert g.run() == f"PASS {g.head} base={g.state()['remote']['base_sha']} passed=13"
    assert g.gates()[-1]["host"] == {"passed": 13, "failed": 0}


def test_node_counts_are_summed_over_2_hosts(g):
    g.cfg["gate"]["default"]["kind"] = "node"
    g.host("h1", suite="TAP version 13\nok 1 - a\n# tests 6\n# pass 6\n# fail 0\n")
    g.host("h2", suite="TAP version 13\n# 3 passed in a comment\n# tests 3\n# pass 3\n# fail 0\n")
    assert g.run().endswith(" passed=9")
    assert g.gates()[-1]["host"] == {"passed": 9, "failed": 0}


@pytest.mark.parametrize("kind", ["python", "node"])
def test_the_kind_picks_the_commands(g, kind):
    g.cfg["gate"]["default"]["kind"] = kind
    for h in ("h1", "h2"):
        g.host(h, suite="# pass 1\n# fail 0\n" if kind == "node" else PASS_PY)
    assert g.run().startswith("PASS ")
    calls = g.ssh_calls()
    assert [c["tool"] for c in calls] == ["scp", "ssh", "ssh"] * 2
    assert [c["argv"][0] for c in calls if c["tool"] == "ssh"] == ["h1", "h1", "h2", "h2"]
    assert calls[0]["argv"][1] == "h1:gate-7.bundle"
    setup, suite = calls[1]["argv"][1], calls[2]["argv"][1]
    folder = f"~/work/gate-7-{g.head[:12]}-"
    assert f"git clone -q -b gate ~/gate-7.bundle {folder}" in setup and f"rm -rf {folder}" in suite
    if kind == "node":
        assert "npm ci --no-audit --no-fund" in setup and "npm test" in suite and "pytest" not in suite + setup
    else:
        assert "python3 -m pytest -q" in suite and "npm" not in suite + setup


def test_each_host_output_file_is_whole(g):
    big = "".join(f"line {n} of the run\n" for n in range(6000)) + "6000 passed in 9.0s\n"
    g.host("h1", suite=big)
    assert g.run().startswith("PASS ")
    assert (g.out_dir() / "h1.out").read_text(encoding="utf-8") == big
    assert (g.out_dir() / "h2.out").read_text(encoding="utf-8") == PASS_PY


# AC 3: the failures


def test_2_failed_tests_on_1_host_give_failures_json_1_event_no_record_and_fail(g):
    g.host("h1", suite=("..FF\n--- Captured log call ---\nERROR    app:a.py:3 a log line\n"
                        "=== short test summary info ===\nFAILED tests/a.py::x - assert 1 == 2\n"
                        "FAILED tests/a.py::y[1] - KeyError\n2 failed, 2 passed in 0.5s\n", 1))
    path = g.out_dir() / "failures.json"
    assert g.run() == f"FAIL 6/2 - {path}"
    assert json.loads(path.read_text(encoding="utf-8")) == [{"host": "h1", "test": "tests/a.py::x"},
                                                            {"host": "h1", "test": "tests/a.py::y[1]"}]
    events = g.events("gate_failed")
    assert len(events) == 1 and events[0]["passed"] == 6 and events[0]["failed"] == 2
    assert events[0]["tests"] == ["tests/a.py::x", "tests/a.py::y[1]"]
    assert g.gates() is None and g.events("stop") == []


def test_pytest_errors_are_failures(g):
    g.host("h2", suite=("E\n=== short test summary info ===\nERROR tests/b.py - ImportError\n"
                        "1 passed, 1 error in 0.1s\n", 2))
    assert g.run().startswith("FAIL 5/1 - ")
    assert json.loads((g.out_dir() / "failures.json").read_text()) == [{"host": "h2", "test": "tests/b.py"}]


def test_node_not_ok_lines_are_the_failures_and_the_event_has_at_most_20(g):
    g.cfg["gate"]["default"]["kind"] = "node"
    g.host("h1", suite=("".join(f"not ok {n} - t{n}\n" for n in range(25)) + "# pass 1\n# fail 25\n", 1))
    g.host("h2", suite="# pass 2\n# fail 0\n")
    assert g.run().startswith("FAIL 3/25 - ")
    assert len(json.loads((g.out_dir() / "failures.json").read_text())) == 25
    assert g.events("gate_failed")[0]["tests"] == [f"t{n}" for n in range(20)]


# AC 4: the record

REVIEWER = """The review.

```
[High] a.py:3 the loop never ends
```
  [Low] a nit
[Low] another nit
not a [Medium] finding
MUTANTS: 3/4 killed

REVIEW: REWORK
"""


def test_a_pass_records_the_finding_count_of_the_reviewer_reply(g):
    g.reply(2, REVIEWER)
    st = g.state()
    st["steps"][1]["last_line"] = "REVIEW: REWORK"
    state.save(g.cfg, st)
    assert g.run().startswith("PASS ")
    rec = g.gates()[-1]
    assert rec["review"] == {"findings": 3, "critical": 0, "high": 1, "medium": 0, "low": 2}
    assert rec["mutants"] == {"killed": 3, "total": 4} and rec["reviewer"] == "REWORK"
    assert rec["host"] == {"passed": 8, "failed": 0} and rec["second"] is None


def second_step(g, line: str, seconds: float = 42.5, outcome: dict | None = {"verdict": "DONE"}, n: int = 3) -> None:
    st = g.state()
    folder = state.item_dir(g.cfg, "7") / "runs" / f"{n:03d}-second-reviewer"
    folder.mkdir(parents=True)
    (folder / "reply.txt").write_text(f"the second review\n{line}\n", encoding="utf-8")
    st["steps"].append({"n": n, "stage": "review", "role": "second-reviewer", "run_folder": str(folder),
                        "status": "OK", "last_line": line, "usd": 0.5, "head_after": None, "seconds": seconds,
                        "outcome": outcome})
    state.save(g.cfg, st)


def test_second_is_the_second_reviewers_last_line(g):
    second_step(g, "CODE-REVIEW: 3 findings (0 critical, 1 high, 0 medium, 2 low)")
    assert g.run().startswith("PASS ")
    assert g.gates()[-1]["second"] == {"findings": 3, "critical": 0, "high": 1, "medium": 0, "low": 2,
                                       "seconds": 42.5}
    assert g.gates()[-1]["reviewer"] == "CLOSE"


def test_a_low_item_with_no_second_review_records_no_second(g):
    g.set(tier="Low")
    assert g.run().startswith("PASS ")
    assert g.gates()[-1]["second"] is None


def test_an_unavailable_second_review_records_no_second(g):
    second_step(g, "UNAVAILABLE: no quota", outcome=None)
    assert g.run().startswith("PASS ")
    assert g.gates()[-1]["second"] is None


def test_a_second_review_of_an_earlier_round_is_not_the_second_of_an_unavailable_last_round(g):
    """Round 1: a second review with findings; a rework; round 2: the reviewer CLOSE and the second review
    UNAVAILABLE. The second of the gate is the last round's: none, never the round-1 line."""
    second_step(g, "CODE-REVIEW: 2 findings (0 critical, 1 high, 0 medium, 1 low)")
    st = g.state()
    reviewer = st["steps"][1]
    st["steps"].append({**st["steps"][0], "n": 4, "stage": "rework", "role": "rework",
                        "last_line": "REWORK: DONE", "outcome": {"verdict": "DONE"}})
    st["steps"].append({**reviewer, "n": 5})
    state.save(g.cfg, st)
    second_step(g, "UNAVAILABLE: no quota", outcome=None, n=6)
    assert g.run().startswith("PASS ")
    assert g.gates()[-1]["second"] is None


def test_the_second_review_of_the_last_round_is_recorded_after_a_rework(g):
    second_step(g, "CODE-REVIEW: 2 findings (0 critical, 1 high, 0 medium, 1 low)")
    st = g.state()
    st["steps"].append({**st["steps"][0], "n": 4, "stage": "rework", "role": "rework",
                        "last_line": "REWORK: DONE", "outcome": {"verdict": "DONE"}})
    st["steps"].append({**st["steps"][1], "n": 5})
    state.save(g.cfg, st)
    second_step(g, "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)", seconds=7.0, n=6)
    assert g.run().startswith("PASS ")
    assert g.gates()[-1]["second"] == {"findings": 0, "critical": 0, "high": 0, "medium": 0, "low": 0,
                                       "seconds": 7.0}


# The other endings (answer 1 of the spec): STOP, no record, 1 stop event


def stop_case(g, case):
    if case == "not ready":
        g.set(status="waiting")
    elif case == "merged":
        st = g.state()
        st["records"]["merge"] = {"sha": "ab" * 20, "time": "t", "by": "main"}
        state.save(g.cfg, st)
    elif case == "by hand":
        st = g.state()
        st["records"]["by_hand"] = {"note": "n", "time": "t"}
        state.save(g.cfg, st)
    elif case == "not pushed":
        g.set(pushed="cd" * 20)
    elif case == "no mutants":
        g.reply(2, "REVIEW: CLOSE\n")
    elif case == "bad mutants":
        g.reply(2, "MUTANTS: 5/4 killed\nREVIEW: CLOSE\n")
    elif case == "no review line":
        st = g.state()
        st["steps"][1]["last_line"] = "something else"
        state.save(g.cfg, st)
    elif case == "bad second":
        second_step(g, "CODE-REVIEW: 2 findings (0 critical, 0 high, 0 medium, 1 low)")
    elif case == "no kind":
        del g.cfg["gate"]["default"]["kind"]
    elif case == "no hosts":
        g.cfg["gate"]["hosts"] = []
    elif case == "scp fails":
        g.host("h2", scp=("no route\n", 1))
    elif case == "clone fails":
        g.host("h1", setup=("fatal\n", 128))
    elif case == "npm ci fails":
        g.cfg["gate"]["default"]["kind"] = "node"
        g.host("h1", setup=("npm ERR!\n", 1))
    elif case == "exit with 0 failed":
        g.host("h1", suite=("4 passed in 0.1s\n", 1))
    elif case == "no count line":
        g.host("h2", suite="collected nothing\n")
    elif case == "no node counts":
        g.cfg["gate"]["default"]["kind"] = "node"
        g.host("h1", suite="# pass 3\n")
    elif case == "timeout":
        g.cfg["gate"]["command_seconds"] = 1e-9
    elif case == "ssh fails in the suite":
        g.host("h1", suite=("1 failed, 3 passed in 0.1s\nConnection to h1 closed by remote host.\n", 255))


STOPS = ["not ready", "merged", "by hand", "not pushed", "no mutants", "bad mutants", "no review line", "bad second",
         "no kind", "no hosts", "scp fails", "clone fails", "npm ci fails", "exit with 0 failed", "no count line",
         "no node counts", "timeout", "ssh fails in the suite"]


@pytest.mark.parametrize("case", STOPS)
def test_each_other_ending_is_a_stop_with_no_record_and_1_stop_event(g, case):
    stop_case(g, case)
    result = g.run()
    assert result.startswith("STOP "), result
    assert g.gates() is None and g.events("gate_failed") == []
    stops = g.events("stop")
    assert len(stops) == 1 and stops[0]["text"] == result[len("STOP "):][:200]


def test_command_seconds_limit_the_whole_host_not_each_call(g):
    g.cfg["gate"]["command_seconds"] = 1.5
    for part in ("scp", "setup", "suite"):
        (g.gfakes / "plans" / "h1" / f"{part}.sleep").write_text("0.6", encoding="utf-8")
    assert g.run() == "STOP h1: timed out after 1.5 s"
    assert g.gates() is None


def test_a_timeout_keeps_the_output_of_the_call_that_timed_out(g):
    g.cfg["gate"]["command_seconds"] = 1.5
    plan = g.gfakes / "plans" / "h1"
    (plan / "suite.before").write_text("tests/test_a.py ....\n", encoding="utf-8")
    (plan / "suite.sleep").write_text("5", encoding="utf-8")
    assert g.run() == "STOP h1: timed out after 1.5 s"
    assert "tests/test_a.py ....\n" in (g.out_dir() / "h1.out").read_text(encoding="utf-8")


def test_the_hosts_of_the_repo_table_replace_the_gate_hosts(g):
    g.cfg["gate"]["default"]["hosts"] = ["h2"]
    assert g.run().startswith("PASS ")
    assert {c["argv"][1].split(":")[0] if c["tool"] == "scp" else c["argv"][0] for c in g.ssh_calls()} == {"h2"}
    assert g.gates()[-1]["host"] == {"passed": 4, "failed": 0}


def test_an_empty_hosts_of_the_repo_table_means_no_hosts_and_stops(g):
    g.cfg["gate"]["default"]["hosts"] = []
    assert g.run() == "STOP no test hosts for default"
    assert g.ssh_calls() == [] and g.gates() is None and len(g.events("stop")) == 1


def test_an_unsafe_work_folder_git_stops_before_the_clone(g, monkeypatch):
    git(g.work, "config", "--local", "wb.extra", "1")
    calls = []
    real = gate.git
    monkeypatch.setattr(gate, "git", lambda folder, *args, **kw: calls.append(args) or real(folder, *args, **kw))
    assert g.run() == "STOP the git config of the work folder has keys that a clone does not write: wb.extra"
    assert calls == [] and g.ssh_calls() == [] and g.gates() is None and len(g.events("stop")) == 1


@pytest.mark.parametrize("kind, command", [("python", 'python3 -m pytest -q --basetemp="$PWD.p"'),
                                           ("node", "npm test")])
def test_the_suite_runs_under_a_host_timeout_in_a_folder_of_the_run_that_it_deletes(g, kind, command):
    import re

    g.cfg["gate"]["default"]["kind"] = kind
    g.cfg["gate"]["command_seconds"] = 90.5
    for h in ("h1", "h2"):
        g.host(h, suite="# pass 1\n# fail 0\n" if kind == "node" else PASS_PY)
    assert g.run().startswith("PASS ")
    calls = [c["argv"][1] for c in g.ssh_calls() if c["tool"] == "ssh"]
    folder = re.escape(f"~/work/gate-7-{g.head[:12]}-") + "[0-9]{8}T[0-9]{6}Z"
    for setup, suite in (calls[0:2], calls[2:4]):
        d = re.search(f"git clone -q -b gate ~/gate-7\\.bundle ({folder})( |$)", setup).group(1)
        assert suite == (f'(cd {d} && TMPDIR="$PWD.t" timeout --kill-after=30 91 {command}; code=$?;'
                         f" cd ~ && rm -rf {d} {d}.p {d}.t; exit $code) 2>&1")


def test_a_failed_clone_still_deletes_the_bundle(g, tmp_path):
    import re
    import subprocess

    g.host("h1", setup=("fatal\n", 128))
    assert g.run() == "STOP h1: the clean clone failed (exit 128)"
    calls = [c["argv"] for c in g.ssh_calls() if c["tool"] == "ssh"]
    assert [c[0] for c in calls] == ["h1"]
    d = re.escape(f"~/work/gate-7-{g.head[:12]}-") + "[0-9]{8}T[0-9]{6}Z"
    setup = re.fullmatch(f"\\(mkdir -p ~/work && git clone -q -b gate ~/gate-7\\.bundle ({d}) ; c=\\$\\? ; "
                         "rm -f ~/gate-7\\.bundle ; \\[ \\$c -eq 0 \\] \\|\\| exit \\$c ; mkdir -p \\1\\.t\\) 2>&1",
                         calls[0][1])
    assert setup
    home = tmp_path / "host-home"  # the setup in a real shell: a bad bundle, the clone fails, the bundle goes
    home.mkdir()
    (home / "gate-7.bundle").write_text("not a bundle", encoding="utf-8")
    r = subprocess.run(["bash", "-c", calls[0][1]], env={**os.environ, "HOME": str(home)}, capture_output=True)
    assert r.returncode == 128 and not (home / "gate-7.bundle").exists()
    assert not (home / "work" / setup.group(1)[len("~/work/"):]).exists()


def test_a_rerun_deletes_the_outputs_of_the_earlier_run_of_the_head(g):
    g.host("h2", suite=("F\n=== short test summary info ===\nFAILED tests/a.py::x\n1 failed in 0.1s\n", 1))
    assert g.run().startswith("FAIL ")
    assert sorted(p.name for p in g.out_dir().iterdir()) == ["failures.json", "h1.out", "h2.out"]
    g.cfg["gate"]["hosts"] = ["h1"]
    assert g.run().startswith("PASS ")
    assert sorted(p.name for p in g.out_dir().iterdir()) == ["h1.out"]


def test_a_live_lock_stops(g):
    from wb import run

    fd = run.take(run.lock_path(g.cfg, "7"))
    try:
        assert g.run().startswith("STOP ")
    finally:
        run.release(run.lock_path(g.cfg, "7"), fd)
    assert g.gates() is None


# The command


def test_the_command_starts_a_detached_run_and_the_foreground_prints_the_result(g, monkeypatch, capsys):
    from wb import run

    spawned = []
    monkeypatch.setattr(run, "spawn", lambda argv, log: spawned.append((argv, log)))
    assert cli.main(["gate", "7"], cfg=g.cfg, personas=g.personas) == 0
    log = state.item_dir(g.cfg, "7") / "gate.log"
    assert spawned == [([sys.executable, "-m", "wb", "gate", "7", "--foreground"], log)]
    assert capsys.readouterr().out == f"WB: GATE 7 STARTED - log {log}\n"
    assert cli.main(["gate", "7", "--foreground"], cfg=g.cfg, personas=g.personas) == 0
    assert capsys.readouterr().out.startswith(f"WB: GATE 7 PASS {g.head} base=")


@pytest.mark.parametrize("key, value", [("hosts", "h1"), ("command_seconds", 0), ("default", "x"),
                                        ("default.kind", "ruby"), ("default.hosts", [1])])
def test_a_bad_type_is_a_usage_error(g, monkeypatch, capsys, key, value):
    from wb import run

    monkeypatch.setattr(run, "spawn", lambda argv, log: pytest.fail("spawned"))
    table = g.cfg["gate"]
    *parents, last = key.split(".")
    for p in parents:
        table = table[p]
    table[last] = value
    assert cli.main(["gate", "7"], cfg=g.cfg, personas=g.personas) == 2
    assert "gate." in capsys.readouterr().err


@pytest.mark.parametrize("module", ["wb.deliver", "wb.gate", "wb.cli"])
def test_each_module_imports_first_with_no_cycle(module):
    import subprocess

    r = subprocess.run([sys.executable, "-c", f"import {module}"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# AC 5: the docs


def test_the_readme_has_the_gate_row_and_the_example_config_the_gate_table():
    readme = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    assert readme.count("\n| `gate` | ") == 1 and "python -m wb gate <id> [--foreground]" in readme
    row = next(line for line in readme.splitlines() if line.startswith("| `gate` | "))
    for text in ("WB: GATE <id> PASS", "FAIL", "CONFLICT", "STOP", "failures.json", "gate_failed", "base", "TMPDIR",
                 "--basetemp"):
        assert text in row, text
    with (ROOT / "config" / "workbench.example.toml").open("rb") as f:
        table = tomllib.load(f)["gate"]
    assert table["hosts"] == [] and table["command_seconds"] == 3600 and table["default"]["kind"] == "python"
    assert "[gate.<repos name>]" in (ROOT / "config" / "workbench.example.toml").read_text(encoding="utf-8")
