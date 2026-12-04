"""the usage block of `wb status`, its samples, and the number format of `wb status`."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import stat
import time
import types

import pytest

from conftest import ROOT
from runner import UsageError
from wb import state, status, usage
from wb.cli import main
from wb_fakes import make_cfg

FIXTURES = ROOT / "tests" / "fixtures" / "usage"
CODEX_TIME = dt.datetime(2026, 11, 2, 2, 32, 2, 740000, tzinfo=dt.timezone.utc)  # the event of the capture
CLAUDE_LINE = "  claude claude-token: 5h not reported; weekly 6.0% used, resets Nov 28, 7:00 PM CST"
REVIEW_LINE = "  claude review-token: 5h not reported; weekly not reported"
CODEX_LINE = "  codex codex: 5h 1.0% used, resets Nov 2, 1:24 AM CST; weekly 14.0% used, resets Nov 4, 3:54 AM CST"
AGY_LINES = ["  antigravity Gemini Models: 5h 0.0% used, resets Nov 22, 6:13 PM CST;"
             " weekly 0.7% used, resets Nov 28, 11:43 PM CST",
             "  antigravity Claude and GPT models: 5h 0.0% used, resets Nov 22, 6:13 PM CST;"
             " weekly 0.0% used, resets Nov 29, 1:13 PM CST",
             "  antigravity Gemini 4 Argon: 5h not reported; weekly 0.0% used, resets Nov 29, 1:13 PM CST"]


def out(capsys):
    return capsys.readouterr().out.splitlines()


def quota(lines):
    """The lines of the block less the counts, the hits and the trend of each group."""
    return [x for x in lines if not re.match(r"  \S+ (steps|hits|trend): ", x)]


# AC 7: the number format

@pytest.mark.parametrize("value,text", [(1234, "1,234"), (0, "0"), (1234567, "1,234,567"), (-1234, "-1,234")])
def test_format_int(value, text):
    assert status.num(value) == text


@pytest.mark.parametrize("value,text", [(41, "41.0%"), (41.0, "41.0%"), (6.000000000000001, "6.0%"),
                                        (100, "100.0%"), (99.94, "99.9%"), (1234.56, "1,234.6%")])
def test_format_percent(value, text):
    assert status.percent(value) == text


@pytest.mark.parametrize("value,text", [(12345.67, "12,345.7"), (0.04, "0.0"), (40.0, "40.0"), (3.5, "3.5"),
                                        (0.25, "0.2"), (1234567.89, "1,234,567.9")])
def test_format_float(value, text):
    assert status.num(value) == text


@pytest.mark.parametrize("value,text", [(True, "True"), (None, "None"), ("unpriced", "unpriced")])
def test_format_leaves_what_is_not_a_number(value, text):
    assert status.num(value) == text and status.real(value) == text


def big_item(cfg):
    st = state.new("9")
    st.update(limits={"usd": 1500, "hours": 1200, "rounds": 1200}, rounds_used=1001, usd=1234.5678,
              seconds=3600.0 * 1234.56, records={"answers": [{}] * 1001, "gates": [{}] * 1002,
                                                 "diff": {"files": 1003, "added": 12345, "deleted": 1000}})
    st["steps"] = [{"n": 1, "stage": "build", "role": "builder", "runner": "fake-builder", "run_folder": "/runs/1",
                    "status": "OK", "last_line": "BUILD: READY x", "reason": "why", "usd": 1234.5678,
                    "seconds": 12345.67, "tokens": {"input": 1234567, "cache_read": 0, "cache_write": 0,
                                                    "output": 1},
                    "head_before": None, "head_after": None, "outcome": None}]
    state.save(cfg, st)


def test_format_in_the_line_and_the_detail(tmp_path, capsys):
    cfg, personas = make_cfg(tmp_path)
    big_item(cfg)
    first = "9 stage=spec-check status=running state=queued rounds=1,001/1,200 usd=1,234.6/1,500.0 hours=1,234.6/1,200.0"
    assert main(["status"], cfg=cfg, personas=personas) == 0
    assert out(capsys)[0] == first
    assert main(["status", "9"], cfg=cfg, personas=personas) == 0
    lines = out(capsys)
    assert lines[0] == first
    assert lines[1] == ("  step 1: build builder on fake-builder: OK usd=1,234.6 seconds=12,345.7 last line:"
                        " BUILD: READY x (run folder: /runs/1)")
    # the 5 detail lines of the derived state come before the records line
    assert [x for x in lines if x.startswith("  records: ")] == [
        "  records: answers=1,001 gates=1,002 diff=1,003 files +12,345 -1,000"]


def test_format_not_in_json(tmp_path, capsys):
    cfg, personas = make_cfg(tmp_path)
    big_item(cfg)
    assert main(["status", "9", "--json"], cfg=cfg, personas=personas) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["item_seconds"] == 3600.0 * 1234.56
    assert data["total"]["usd"] == 1234.5678 and data["total"]["input"] == 1234567
    assert data["total"]["seconds"] == 12345.67


# AC 1: the quota snapshot

class Sources:
    """The 3 real sources on the captures: a step stream in the state home, a codex session file under a fake
    HOME, and a fake agy there that records its HOME."""

    def __init__(self, tmp_path, monkeypatch):
        self.cfg, self.personas = make_cfg(tmp_path)
        self.cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
        self.home = tmp_path / "user"
        monkeypatch.setenv("HOME", str(self.home))
        for group in usage.GROUPS:
            monkeypatch.setitem(usage.SOURCES, group, getattr(usage, group))
        run = state.home(self.cfg) / "1" / "runs" / "001-builder"
        run.mkdir(parents=True)
        (run / "stdout.txt").write_text('{"type":"system"}\n' + (FIXTURES / "claude-rate-limit-event.jsonl")
                                        .read_text(encoding="utf-8") + '{"type":"result"}\n', encoding="utf-8")
        self.session = self.home / ".codex" / "sessions" / "2026" / "11" / "02" / "rollout.jsonl"
        self.session.parent.mkdir(parents=True)
        shutil.copy(FIXTURES / "codex-rate-limits.jsonl", self.session)
        self.agy_home = tmp_path / "agy home"
        self.agy_home.mkdir()
        self.cfg["usage"] = {"antigravity_home": str(self.agy_home)}
        self.seen = tmp_path / "agy-seen.txt"
        self.agy = self.home / ".local" / "bin" / "agy"
        self.agy.parent.mkdir(parents=True)
        self.agy.write_text(f'#!/bin/sh\nprintf "%s|%s" "$HOME" "$*" > "{self.seen}"\n'
                            f'cat "{FIXTURES / "antigravity-usage.json"}"\n', encoding="utf-8")
        self.agy.chmod(self.agy.stat().st_mode | stat.S_IXUSR)

    def block(self, now=CODEX_TIME + dt.timedelta(minutes=5)):
        return quota(usage.block(self.cfg, status.items(self.cfg), now=now))


@pytest.fixture
def sources(tmp_path, monkeypatch):
    return Sources(tmp_path, monkeypatch)


def test_snapshot_ok(sources):
    assert sources.block() == ["usage:", CLAUDE_LINE, REVIEW_LINE, CODEX_LINE, *AGY_LINES]


def pin_clock(monkeypatch, now):
    """The clock of wb.usage for a test that runs `wb status`, which passes no now: a fixed time keeps the reset
    times of the captures in the future on every run."""
    class Pinned(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(usage, "dt", types.SimpleNamespace(datetime=Pinned, date=dt.date, timedelta=dt.timedelta,
                                                           timezone=dt.timezone))


def test_snapshot_ok_through_wb_status(sources, monkeypatch, capsys):
    pin_clock(monkeypatch, CODEX_TIME + dt.timedelta(minutes=5))
    assert main(["status"], cfg=sources.cfg, personas=sources.personas) == 0
    assert quota(out(capsys)) == ["usage:", CLAUDE_LINE, REVIEW_LINE, CODEX_LINE, *AGY_LINES]


def test_snapshot_samples_of_the_captures(sources):
    samples = usage.snapshot(sources.cfg, now=CODEX_TIME)
    assert {k for s in samples for k in s} == {"time", "group", "credential", "window", "used_percent",
                                               "resets_at", "source", "error"}
    claude = [s for s in samples if s["group"] == "claude"]
    assert claude == [{"time": "2026-11-02T02:32:02Z", "group": "claude", "credential": "claude-token",
                       "window": "weekly", "used_percent": 6.0, "resets_at": "2026-11-29T01:00:00Z",
                       "source": "claude-stream", "error": None}]
    codex = [(s["window"], s["used_percent"], s["resets_at"]) for s in samples if s["group"] == "codex"]
    assert codex == [("5h", 1.0, "2026-11-02T07:24:47Z"), ("weekly", 14.0, "2026-11-04T09:54:19Z")]
    agy = [(s["credential"], s["window"], s["resets_at"]) for s in samples if s["group"] == "antigravity"]
    assert agy[0] == ("Gemini Models", "weekly", "2026-11-29T05:43:52Z") and len(agy) == 5


def test_snapshot_keeps_each_weekly_window_and_shows_the_all_model_one(sources):
    run = state.home(sources.cfg) / "1" / "runs" / "001-builder" / "stdout.txt"
    ev = json.loads((FIXTURES / "claude-rate-limit-event.jsonl").read_text(encoding="utf-8"))
    ev["rate_limit_info"]["unifiedWindows"] = {
        "seven_day_opus": {"utilization": 0.9, "resetsAt": 1795914000},
        "seven_day": {"utilization": 0.25, "resetsAt": 1795914000},
        "five_hour": {"utilization": 0.5, "resetsAt": 1795914000}}
    run.write_text(json.dumps(ev) + "\n", encoding="utf-8")
    windows = [s["window"] for s in usage.snapshot(sources.cfg) if s["group"] == "claude"]
    assert windows == ["seven_day_opus", "weekly", "5h"]
    assert sources.block()[1] == ("  claude claude-token: 5h 50.0% used, resets Nov 28, 7:00 PM CST;"
                                  " weekly 25.0% used, resets Nov 28, 7:00 PM CST")


def test_snapshot_claude_takes_the_newest_stream_with_an_event(sources):
    home = state.home(sources.cfg)
    old = home / "1" / "runs" / "001-builder" / "stdout.txt"
    newer = home / "2" / "runs" / "001-builder" / "stdout.txt"
    newest = home / "2" / "runs" / "002-reviewer" / "stdout.txt"  # a codex stream: no event
    ev = json.loads(old.read_text(encoding="utf-8").splitlines()[1])
    ev["rate_limit_info"]["unifiedWindows"]["seven_day"]["utilization"] = 0.5
    for path, text in ((newer, json.dumps(ev) + "\n"), (newest, '{"type":"turn.completed"}\n')):
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
    t = time.time()
    for i, path in enumerate((old, newer, newest)):
        os.utime(path, (t + i, t + i))
    assert sources.block()[1].startswith("  claude claude-token: 5h not reported; weekly 50.0% used")


def test_snapshot_with_no_data(tmp_path, capsys):
    cfg, personas = make_cfg(tmp_path)
    assert main(["status"], cfg=cfg, personas=personas) == 0
    assert quota(out(capsys)) == ["usage:", "  claude claude-token: 5h not reported; weekly not reported",
                                  REVIEW_LINE, "  codex: not reported", "  antigravity: not reported"]


def raises(error):
    def source(cfg, now, probe):
        raise error
    return source


@pytest.mark.parametrize("error,why", [
    (usage.SourceError("agy exited 3"), "agy exited 3"),
    (PermissionError(13, "Permission denied", "/secret/path/token"), "Permission denied"),
    (KeyError("/secret/path"), "bad data (KeyError)"),
    (ValueError("sk-" + "x" * 20), "bad data (ValueError)")])
def test_snapshot_error(tmp_path, monkeypatch, capsys, error, why):
    cfg, personas = make_cfg(tmp_path)
    state.save(cfg, state.new("7"))
    for group in usage.GROUPS:
        monkeypatch.setitem(usage.SOURCES, group, raises(error))
    assert main(["status"], cfg=cfg, personas=personas) == 0
    lines = quota(out(capsys))
    assert lines[0].startswith("7 stage=spec-check ")
    assert lines[1:] == ["usage:", *(f"  {g}: unavailable: {why}" for g in usage.GROUPS)]


def test_snapshot_timeout(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(usage, "LIMIT", 0.3)
    monkeypatch.setitem(usage.SOURCES, "codex", lambda cfg, now, probe: time.sleep(5))
    start = time.monotonic()
    assert main(["status"], cfg=cfg, personas=personas) == 0
    assert time.monotonic() - start < 3
    assert quota(out(capsys))[3:] == ["  codex: unavailable: no answer in 0.3 s", "  antigravity: not reported"]


def test_snapshot_a_bad_time_zone_shows_utc(sources):
    sources.cfg["pages"]["time_zone"] = "Not/AZone"
    assert sources.block()[1] == ("  claude claude-token: 5h not reported;"
                                  " weekly 6.0% used, resets Nov 29, 1:00 AM UTC")


def test_agy_source_sets_home(sources):
    assert sources.block()[-3:] == AGY_LINES
    assert sources.seen.read_text(encoding="utf-8") == f"{sources.agy_home}|-p /usage --output-format json"


@pytest.mark.parametrize("home,why", [(None, "no sign-in home"), ("relative/home", "bad usage.antigravity_home"),
                                      (7, "bad usage.antigravity_home")])
def test_agy_source_unavailable(sources, home, why):
    if home is None:
        sources.agy_home.rmdir()
    else:
        sources.cfg["usage"]["antigravity_home"] = home
    assert sources.block()[-1] == f"  antigravity: unavailable: {why}"
    assert not sources.seen.exists()


def test_agy_source_default_home_and_a_missing_agy(sources):
    del sources.cfg["usage"]
    assert usage.agy_home(sources.cfg) == sources.home / ".config" / "workbench" / "antigravity-home"
    (sources.home / ".config" / "workbench" / "antigravity-home").mkdir(parents=True)
    sources.agy.unlink()
    assert sources.block()[-1] == "  antigravity: unavailable: agy is not installed"


def test_agy_source_a_failed_agy(sources):
    sources.agy.write_text("#!/bin/sh\necho 'error at /opt/agy/.gemini' >&2\nexit 3\n", encoding="utf-8")
    assert sources.block()[-1] == "  antigravity: unavailable: agy exited 3"


# AC 2: the samples

def fake_sources(monkeypatch, calls=None):
    """1 sample from each group; calls gets the probe flag of each call."""
    def source(group):
        def fn(cfg, now, probe):
            if calls is not None:
                calls.append((group, probe))
            return [usage._sample(group, "c", "weekly", 10.0, "2099-11-29T01:00:00Z", "fake")]  # a reset to come
        return fn
    for group in usage.GROUPS:
        monkeypatch.setitem(usage.SOURCES, group, source(group))


def run_3_steps(tmp_path, monkeypatch):
    from wb import machine
    from wb_fakes import ONE_DOLLAR, reply, start
    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", reply("no last line", ONE_DOLLAR), reply("SPEC-CHECK 7: GO", ONE_DOLLAR))
    r.add("builder", reply("BUILD: BLOCKED - x", ONE_DOLLAR))
    st = machine.run_next(cfg, personas, "7")
    assert [s["role"] for s in st["steps"]] == ["spec-checker", "spec-checker", "builder"]
    return cfg, personas


KEYS = {"time", "group", "credential", "window", "used_percent", "resets_at", "source", "error"}


def test_step_writes_2_samples(tmp_path, monkeypatch):
    calls = []
    fake_sources(monkeypatch, calls)
    cfg, _ = run_3_steps(tmp_path, monkeypatch)
    lines = [json.loads(x) for x in usage.path(cfg).read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 3 * 2 * 3  # 3 steps, 2 snapshots, 3 groups
    assert [(x["trigger"], x["step"]) for x in lines[::3]] == [("step-start", 1), ("step-end", 1), ("step-start", 2),
                                                              ("step-end", 2), ("step-start", 3), ("step-end", 3)]
    for x in lines:
        assert set(x) == KEYS | {"trigger", "item", "step", "adapter"}
        assert (x["item"], x["adapter"], x["error"], x["used_percent"]) == ("7", "fake", None, 10.0)
    assert [x["group"] for x in lines[:3]] == list(usage.GROUPS)
    assert {p for _, p in calls} == {False}  # never a Codex probe in run-next
    assert stat.S_IMODE(usage.path(cfg).stat().st_mode) == 0o600


def test_a_failed_source_runs_the_step(tmp_path, monkeypatch):
    for group in usage.GROUPS:
        monkeypatch.setitem(usage.SOURCES, group, raises(RuntimeError("boom at /secret")))
    cfg, _ = run_3_steps(tmp_path, monkeypatch)
    lines = [json.loads(x) for x in usage.path(cfg).read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 18 and lines[-1]["trigger"] == "step-end"
    assert {x["error"] for x in lines} == {"bad data (RuntimeError)"}
    assert {(x["credential"], x["window"], x["used_percent"]) for x in lines} == {(None, None, None)}


def test_a_failed_snapshot_or_append_runs_the_step(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(usage, "snapshot", lambda cfg, **kw: 1 / 0)
    run_3_steps(tmp_path, monkeypatch)
    assert "wb: the usage samples were not written: bad data (ZeroDivisionError)" in capsys.readouterr().err


def test_a_failed_append_warns_and_the_status_shows(tmp_path, monkeypatch, capsys):
    fake_sources(monkeypatch)
    cfg, personas = make_cfg(tmp_path)
    usage.path(cfg).parent.parent.mkdir(parents=True)
    usage.path(cfg).parent.write_text("not a folder")
    assert main(["status"], cfg=cfg, personas=personas) == 0
    got = capsys.readouterr()
    assert got.out.splitlines()[0] == "usage:" and "the usage samples were not written" in got.err


def test_status_writes_1_sample_and_the_pages_skip_its_folder(tmp_path, monkeypatch, capsys):
    from wb import pages
    calls = []
    fake_sources(monkeypatch, calls)
    cfg, personas = make_cfg(tmp_path)
    state.save(cfg, state.new("7"))
    assert main(["status"], cfg=cfg, personas=personas) == 0
    lines = [json.loads(x) for x in usage.path(cfg).read_text(encoding="utf-8").splitlines()]
    assert [x["group"] for x in lines] == list(usage.GROUPS) and calls == [(g, True) for g in usage.GROUPS]
    assert all(set(x) == KEYS | {"trigger"} and x["trigger"] == "status" for x in lines)
    assert main(["status", "7"], cfg=cfg, personas=personas) == 0  # the detail takes no sample
    assert len(usage.path(cfg).read_text(encoding="utf-8").splitlines()) == 3
    items, bad = pages.read_items(state.home(cfg))
    assert [it["id"] for it in items] == ["7"] and bad == 0


def test_read_leaves_out_a_bad_line(tmp_path):
    cfg, _ = make_cfg(tmp_path)
    usage.path(cfg).parent.mkdir(parents=True)
    usage.path(cfg).write_text('{"group": "codex", "time": "T"}\nnot json\n[1]\n{"group": 1, "time": "T"}\n')
    assert usage.read(cfg) == [{"group": "codex", "time": "T"}]


# AC 3: the Codex probe

@pytest.fixture
def probe(sources, tmp_path, monkeypatch):
    """A fake codex on PATH: it logs its arguments and folder and writes a newer session at 50% used."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    sources.calls = tmp_path / "codex-calls.txt"
    new = json.loads((FIXTURES / "codex-rate-limits.jsonl").read_text(encoding="utf-8"))
    new["payload"]["rate_limits"]["secondary"]["used_percent"] = 50.0
    new["timestamp"] = "2026-11-22T10:00:00.000Z"
    (tmp_path / "new.jsonl").write_text(json.dumps(new) + "\n", encoding="utf-8")
    script = bin_ / "codex"
    script.write_text(f'#!/bin/sh\nprintf "%s|%s\\n" "$*" "$PWD" >> "{sources.calls}"\n'
                      f'mkdir -p "$HOME/.codex/sessions/2026/11/22"\n'
                      f'cp "{tmp_path / "new.jsonl"}" "$HOME/.codex/sessions/2026/11/22/new.jsonl"\n',
                      encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    os.utime(sources.session, (time.time() - 3600, time.time() - 3600))
    sources.probes = lambda: (sources.calls.read_text(encoding="utf-8").splitlines() if sources.calls.exists()
                              else [])
    return sources


def codex_line(lines):
    return next(x for x in lines if x.startswith("  codex"))


def test_codex_probe_fresh(probe):
    assert codex_line(probe.block(now=CODEX_TIME + dt.timedelta(minutes=60))) == CODEX_LINE
    assert probe.probes() == []


def test_codex_probe_stale(probe):
    lines = probe.block(now=CODEX_TIME + dt.timedelta(minutes=60, seconds=1))
    assert codex_line(lines) == ("  codex codex: 5h 1.0% used, resets Nov 2, 1:24 AM CST;"
                                 " weekly 50.0% used, resets Nov 4, 3:54 AM CST")
    calls = probe.probes()
    assert len(calls) == 1
    args, folder = calls[0].split("|")
    assert args == "exec --skip-git-repo-check -s read-only -C " + folder + " " + usage.PROBE
    assert folder != os.getcwd() and not os.path.exists(folder)  # a temp folder, deleted after
    assert {s["source"] for s in usage.read(probe.cfg) if s["group"] == "codex"} == {"codex-probe"}


def test_codex_probe_with_no_session(probe):
    shutil.rmtree(probe.home / ".codex")
    assert "weekly 50.0% used" in codex_line(probe.block())
    assert len(probe.probes()) == 1


def test_codex_probe_never_in_run_next(probe, tmp_path, monkeypatch):
    monkeypatch.setitem(usage.SOURCES, "antigravity", lambda cfg, now, probe: [])
    (tmp_path / "item").mkdir()
    cfg, _ = run_3_steps(tmp_path / "item", monkeypatch)  # today: the capture is weeks old
    assert probe.probes() == []
    codex = [s for s in usage.read(cfg) if s["group"] == "codex"]
    assert len(codex) == 12 and {(s["source"], s["error"]) for s in codex} == {("codex-session", None)}


def test_codex_probe_failed(probe):
    probe.calls.parent.joinpath("bin", "codex").write_text("#!/bin/sh\nexit 4\n", encoding="utf-8")
    lines = probe.block(now=CODEX_TIME + dt.timedelta(days=1))
    assert codex_line(lines) == "  codex: unavailable: the codex probe exited 4"


# AC 4: the counts

def a_step(n, role, runner, tokens=(1, 2, 3, 4), end=None, run_folder=None):
    return {"n": n, "stage": "build", "role": role, "runner": runner, "run_folder": run_folder or f"/runs/{n}",
            "status": "OK", "last_line": "X", "reason": "why", "usd": 0.5, "seconds": 1.0,
            "tokens": dict(zip(status.TOKENS, tokens)), "head_before": None, "head_after": None, "outcome": None}


def three_items(cfg):
    # the model names of the group of the other adapter: the group is the adapter, never the model
    cfg["runners"]["main"] = {"adapter": "claude", "model": "gpt-5-codex"}
    cfg["runners"]["second"] = {"adapter": "codex", "model": "claude-opus-5-5"}
    steps = {"a": [a_step(1, "builder", "main", (1000, 2000, 3000, 4000)), a_step(2, "reviewer", "main"),
                   a_step(3, "second-reviewer", "second", (10, 0, None, 5))],
             "b": [a_step(1, "spec-checker", "main")],
             "c": [a_step(1, "rework", "second", (1, None, None, 1)), a_step(2, "builder", "gone"),
                   a_step(3, "planner", "fake-builder")]}
    for item_id, of in steps.items():
        st = state.new(item_id)
        st["steps"] = of
        state.save(cfg, st)


def test_counts_by_adapter_and_role(tmp_path):
    cfg, _ = make_cfg(tmp_path)
    three_items(cfg)
    lines = usage.block(cfg, status.items(cfg))
    zero = ", ".join(f"{r} 0" for r in usage.ROLES)
    assert [x for x in lines if " steps: " in x] == [
        "  claude steps: items 2; builder 1, reviewer 1, rework 0, spec-checker 1, product-owner 0, architect 0,"
        " agentic-reviewer 0, second-reviewer 0; tokens input 1,002, cache_read 2,004, cache_write 3,006,"
        " output 4,008",
        "  codex steps: items 2; builder 0, reviewer 0, rework 1, spec-checker 0, product-owner 0, architect 0,"
        " agentic-reviewer 0, second-reviewer 1; tokens input 11, cache_read 0, cache_write 0, output 6",
        f"  antigravity steps: items 0; {zero}; tokens input 0, cache_read 0, cache_write 0, output 0",
        "  fake steps: items 1; builder 0, reviewer 0, rework 0, spec-checker 0, product-owner 0, architect 0,"
        " agentic-reviewer 0, second-reviewer 0, planner 1; tokens input 1, cache_read 2, cache_write 3, output 4",
        "  unknown steps: items 1; builder 1, reviewer 0, rework 0, spec-checker 0, product-owner 0, architect 0,"
        " agentic-reviewer 0, second-reviewer 0; tokens input 1, cache_read 2, cache_write 3, output 4"]
    # each group's counts follow its quota lines; the extra rows have no quota line and come last
    claude_steps = next(x for x in lines if x.startswith("  claude steps: "))
    assert lines.index("  codex: not reported") == lines.index(claude_steps) + 3  # + the hits and the trend
    assert lines[-2].startswith("  fake steps: ") and lines[-1].startswith("  unknown steps: ")


def test_counts_skip_an_open_step(tmp_path):
    cfg, _ = make_cfg(tmp_path)
    three_items(cfg)
    st = state.load(cfg, "b")
    st["open_step"] = {"n": 2, "stage": "build", "role": "builder", "runner": "main", "run_folder": "/runs/2",
                       "head_before": None, "start": "T"}
    state.save(cfg, st)
    assert usage.counts(cfg, status.items(cfg))["claude"]["roles"]["builder"] == 1


# AC 5: the limit hits

NOW = dt.datetime(2026, 11, 22, 12, 0, tzinfo=dt.timezone.utc)


def at(days_ago, group="codex", window="5h", used=100.0, resets="R1", credential="c", **extra):
    return {"time": usage._iso(NOW - dt.timedelta(days=days_ago)), "group": group, "credential": credential,
            "window": window, "used_percent": used, "resets_at": resets, "source": "x", "error": None, **extra}


def test_hits_same_window_once():
    assert usage.hits([at(1), at(1.01), at(1.02, used=104.0)], NOW) == {"codex": {7: 1, 30: 1, "weekly": 0}}


def test_hits_two_windows():
    assert usage.hits([at(1), at(1.1, resets="R2"), at(1.2, resets="R2")], NOW)["codex"][7] == 2


def test_hits_the_credential_is_in_the_key():
    assert usage.hits([at(1), at(1, credential="d")], NOW)["codex"][7] == 2  # 


def test_hits_99_9():
    assert usage.hits([at(1, used=99.9), at(1, used=99.99999), at(1, used=None), at(1, used=True)], NOW) == {}


def test_hits_7_and_30_days():
    edge = dt.timedelta(days=7)
    samples = [at(0, resets="now"), at(7 - 2 / 86400, resets="in 7"), at(7, resets="out of 7"),
               at(29.9, resets="in 30"), at(30, resets="out of 30"), at(-1, resets="future")]
    assert usage.hits(samples, NOW)["codex"] == {7: 2, 30: 4, "weekly": 0}
    assert NOW - edge == usage._time(samples[2]["time"])  # exactly 7 days old is outside (now - 7 days, now]


def test_hits_dated_by_the_first_sample():
    assert usage.hits([at(8), at(1)], NOW)["codex"] == {7: 0, 30: 1, "weekly": 0}


def test_hits_weekly_for_all_time_and_only_the_all_model_window():
    samples = [at(400, window="weekly"), at(1, window="weekly", resets="R2"), at(1, window="weekly", resets="R2"),
               at(1, window="seven_day_opus", group="claude"), at(1, window="weekly", group="claude", resets=None)]
    assert usage.hits(samples, NOW) == {"codex": {7: 0, 30: 0, "weekly": 2}, "claude": {7: 0, 30: 0, "weekly": 1}}


def test_hits_in_the_block_from_the_samples_file(tmp_path, monkeypatch):
    cfg, _ = make_cfg(tmp_path)
    usage.record(cfg, [at(1), at(1), at(10, resets="R2"), at(3, window="weekly", group="antigravity")])
    monkeypatch.setitem(usage.SOURCES, "codex", lambda cfg, now, probe: [at(0, resets="R3")])
    lines = usage.block(cfg, [], now=NOW)
    assert [x for x in lines if " hits: " in x] == [
        "  claude hits: 5h 0 in 7 days, 0 in 30 days; weekly 0 in all",
        "  codex hits: 5h 2 in 7 days, 3 in 30 days; weekly 0 in all",  # the sample of this status counts too
        "  antigravity hits: 5h 0 in 7 days, 0 in 30 days; weekly 1 in all"]
    assert lines.index("  codex hits: 5h 2 in 7 days, 3 in 30 days; weekly 0 in all") == lines.index(
        next(x for x in lines if x.startswith("  codex steps: "))) + 1


# AC 6: the trend

def test_trend_7_days(tmp_path, monkeypatch):
    cfg, _ = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
    cfg["runners"]["second"] = {"adapter": "codex", "model": "m"}
    tz = usage._time("2026-11-22T00:00:00-06:00").tzinfo
    local = lambda day, hour=12: dt.datetime(2026, 11, day, hour, 0, tzinfo=tz)  # noqa: E731
    samples = [at(0, window="weekly", used=float(day), time=usage._iso(local(day))) for day in range(14, 23)]
    samples += [at(0, window="weekly", used=55.0, time=usage._iso(local(18, 9))),  # the highest of Nov 18
                at(0, window="weekly", used=70.0, time=usage._iso(local(19, 23))),  # Nov 20 in UTC
                at(0, window="5h", used=90.0, time=usage._iso(local(16))),  # not weekly
                at(0, window="weekly", used=None, error="x", time=usage._iso(local(17))),
                at(0, window="weekly", used=99.0, group="antigravity", time=usage._iso(local(17)))]
    usage.record(cfg, samples)
    steps = []
    for n, day in enumerate((14, 15, 15, 20, 21, 22, 21), start=1):
        run = tmp_path / "runs" / str(n)
        run.mkdir(parents=True)
        end = local(day, 23 if day == 21 else 1)  # Nov 21 23:00 is Nov 22 in UTC
        (run / "counters.json").write_text(json.dumps({"end": usage._iso(end)}), encoding="utf-8")
        steps.append(a_step(n, "builder", "second", run_folder=str(run)))
    steps.append(a_step(9, "builder", "second", run_folder=str(tmp_path / "runs" / "none")))  # no counters.json
    st = state.new("t")
    st["steps"] = steps
    state.save(cfg, st)
    now = local(22, 6).astimezone(dt.timezone.utc)
    lines = usage.block(cfg, status.items(cfg), now=now)
    assert next(x for x in lines if x.startswith("  codex trend: ")) == (
        "  codex trend: Nov 15 weekly 15.0%, steps 2; Nov 16 weekly 16.0%, steps 0; Nov 17 weekly 17.0%, steps 0;"
        " Nov 18 weekly 55.0%, steps 0; Nov 19 weekly 70.0%, steps 0; Nov 20 weekly 20.0%, steps 1;"
        " Nov 21 weekly 21.0%, steps 2")
    assert next(x for x in lines if x.startswith("  antigravity trend: ")) == (
        "  antigravity trend: Nov 15 weekly not reported, steps 0; Nov 16 weekly not reported, steps 0;"
        " Nov 17 weekly 99.0%, steps 0; Nov 18 weekly not reported, steps 0; Nov 19 weekly not reported, steps 0;"
        " Nov 20 weekly not reported, steps 0; Nov 21 weekly not reported, steps 0")
    codex = [x for x in lines if x.startswith("  codex")]
    assert [x.split(":")[0] for x in codex] == ["  codex", "  codex steps", "  codex hits", "  codex trend"]


# the code review: a time out of range in the zone, a stream that is gone

def test_a_reset_time_out_of_range_shows_no_reset(sources, monkeypatch):
    sources.cfg["pages"]["time_zone"] = "Asia/Tokyo"  # UTC+9: the last second of year 9999 is out of range there
    bad = usage._sample("codex", "c", "weekly", 5.0, "9999-12-31T23:59:59Z", "fake")  # a reset to come
    monkeypatch.setitem(usage.SOURCES, "codex", lambda cfg, now, probe: [bad])
    usage.record(sources.cfg, [{**bad, "time": "9999-12-31T23:59:59Z"}])
    lines = usage.block(sources.cfg, [], now=NOW)
    assert "  codex c: 5h not reported; weekly 5.0% used" in lines
    assert next(x for x in lines if x.startswith("  codex trend: ")).startswith("  codex trend: Nov 15 weekly not")


def test_snapshot_claude_skips_a_stream_that_is_gone(sources, monkeypatch):
    real = usage._last_json

    def gone(path, test):
        if path.parent.name == "002-reviewer":
            raise FileNotFoundError(2, "No such file or directory")
        return real(path, test)
    run = state.home(sources.cfg) / "1" / "runs" / "002-reviewer"
    run.mkdir()
    (run / "stdout.txt").write_text("x\n")
    monkeypatch.setattr(usage, "_last_json", gone)
    assert sources.block()[1] == CLAUDE_LINE


# the review: a window whose reset time has passed is not current

def test_a_window_past_its_reset_is_not_reported_and_adds_no_trend_value(sources, monkeypatch):
    passed = usage._sample("codex", "c", "weekly", 100.0, "2026-11-20T00:00:00Z", "fake")
    edge = usage._sample("codex", "c", "5h", 100.0, usage._iso(NOW), "fake")  # a reset at now has passed too
    current = usage._sample("codex", "d", "weekly", 40.0, "2026-11-23T00:00:00Z", "fake")
    monkeypatch.setitem(usage.SOURCES, "codex", lambda cfg, now, probe: [passed, edge, current])
    samples = usage.snapshot(sources.cfg, now=NOW)
    assert [(s["credential"], s["window"], s["used_percent"], s["resets_at"]) for s in samples
            if s["group"] == "codex"] == [("c", "weekly", None, "2026-11-20T00:00:00Z"),
                                          ("c", "5h", None, "2026-11-22T12:00:00Z"),
                                          ("d", "weekly", 40.0, "2026-11-23T00:00:00Z")]
    for day in (1, 2):  # 2 statuses on 2 days after the reset
        lines = usage.block(sources.cfg, [], now=NOW + dt.timedelta(days=day))
    assert "  codex c: 5h not reported; weekly not reported" in lines
    assert "  codex hits: 5h 0 in 7 days, 0 in 30 days; weekly 0 in all" in lines
    assert next(x for x in lines if x.startswith("  codex trend: ")).endswith(
        "Nov 22 weekly not reported, steps 0; Nov 23 weekly not reported, steps 0")
    assert {s["used_percent"] for s in usage.read(sources.cfg) if s["credential"] == "c"} == {None}


# the review: the id usage is the folder of the samples

def test_a_new_item_usage_is_refused_before_the_spec_is_read(tmp_path, capsys):
    cfg, personas = make_cfg(tmp_path)
    assert main(["intake", str(tmp_path / "no-spec.md"), "--id", "usage"], cfg=cfg, personas=personas) == 2
    assert "bad item id 'usage': usage is the folder of the usage samples" in capsys.readouterr().err
    with pytest.raises(UsageError, match="the folder of the usage samples"):
        state.new("usage")
    assert state.check_new_id("usages") == "usages" and state.check_new_id("usage-1") == "usage-1"


def test_the_pages_keep_an_item_usage_made_before_the_id_was_reserved(tmp_path, monkeypatch):
    from wb import pages
    fake_sources(monkeypatch)
    cfg, personas = make_cfg(tmp_path)
    st = state.new("7")
    st["id"] = "usage"
    state.save(cfg, st)
    assert (state.home(cfg) / "usage" / "state.json").is_file()
    assert main(["status"], cfg=cfg, personas=personas) == 0  # the samples go into the same folder
    items, bad = pages.read_items(state.home(cfg))
    assert [it["id"] for it in items] == ["usage"] and bad == 0
