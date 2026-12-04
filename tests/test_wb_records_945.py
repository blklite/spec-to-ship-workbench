"""wb records (actor, gate result, repo, role replies, ask time, defect tag)."""

from __future__ import annotations

import datetime as dt
import http.client
import io
import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import runner_fakes
import test_wb_pull
from conftest import ROOT
from runner.step import run_step
from test_wb_gate import Gate
from wb import ado, cli, deliver, doctor, events, gate, intake, machine, notify, pages, pester, state, status, summary
from wb.cli import main
from wb_fakes import GOOD_SPEC_TEXT, HEAD, SPEC, make_cfg, start

SHA = "0123456789abcdef0123456789abcdef01234567"
CR_CLEAN = "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"
CR_BLOCK = "CODE-REVIEW: 1 findings (1 critical, 0 high, 0 medium, 0 low)"
HIGH_SPEC = GOOD_SPEC_TEXT.replace("**Tier:** Medium", "**Tier:** High")


def _tty(text: str):
    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True
    return Tty(text)


def _events(cfg: dict) -> list[dict]:
    path = state.home(cfg) / events.FILE
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


# --- AC 1: Actor ---


def test_approve_high_records_by_owner(tmp_path, monkeypatch):
    cfg, personas, _ = start(tmp_path, monkeypatch, spec_text=HIGH_SPEC)
    monkeypatch.setattr("sys.stdin", _tty("7\n"))
    assert main(["approve", "7", "high"], cfg=cfg, personas=personas) == 0
    (a,) = state.load(cfg, "7")["approvals"]
    assert a["kind"] == "high" and a["by"] == "owner"


@pytest.mark.parametrize("kind", ["merge", "live"])
def test_approve_merge_and_live_record_by_owner(tmp_path, monkeypatch, kind):
    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", "SPEC-CHECK 7: GO").add("builder", "BUILD: READY " + HEAD)
    r.add("second-reviewer", CR_CLEAN).add("reviewer", "REVIEW: CLOSE")
    assert machine.run_next(cfg, personas, "7")["status"] == "ready"
    monkeypatch.setattr("sys.stdin", _tty("7\n"))
    assert main(["approve", "7", kind], cfg=cfg, personas=personas) == 0
    (a,) = state.load(cfg, "7")["approvals"]
    assert a["kind"] == kind and a["by"] == "owner"


def test_answer_by_main_and_owner_store_by(tmp_path, monkeypatch):
    cfg, personas, _ = start(tmp_path, monkeypatch)
    ans = tmp_path / "answer.md"
    ans.write_text("Option A\n", encoding="utf-8")
    for flag, expected in [(["--by", "main"], "main"), ([], "owner")]:
        st = state.load(cfg, "7")
        st.update(status="waiting", question={"case": 2, "text": "Which?", "run_folder": None})
        state.save(cfg, st)
        assert main(["answer", "7", "--file", str(ans), *flag], cfg=cfg, personas=personas) == 0
        rec = state.load(cfg, "7")["records"]["answers"][-1]
        assert set(rec) == {"file", "case", "time", "by"}
        assert rec["by"] == expected and rec["case"] == 2


@pytest.mark.parametrize("by", ["main", "owner"])
def test_rework_by_stores_actor(tmp_path, monkeypatch, by):
    cfg, personas, _ = start(tmp_path, monkeypatch)
    st = state.load(cfg, "7")
    st.update(stage="delivery", status="ready", question=None)
    state.save(cfg, st)
    ans = tmp_path / "rework.md"
    ans.write_text("Fix finding.\n", encoding="utf-8")
    assert main(["rework", "7", "--file", str(ans), "--by", by], cfg=cfg, personas=personas) == 0
    rec = state.load(cfg, "7")["records"]["answers"][-1]
    assert set(rec) == {"file", "case", "time", "by"}
    assert rec["by"] == by and rec["case"] is None


def test_pull_answers_stores_owner(tmp_path):
    cfg, personas = make_cfg(tmp_path)
    test_wb_pull.waiting(cfg, "b1")
    queue = tmp_path / "queue"
    queue.mkdir()
    test_wb_pull.put(queue, "a1.json", test_wb_pull.good())
    assert main(["pull-answers", "--queue", str(queue)], cfg=cfg, personas=personas) == 0
    (rec,) = state.load(cfg, "b1")["records"]["answers"]
    assert set(rec) == {"file", "case", "time", "by"}
    assert rec["by"] == "owner" and rec["case"] == 2


@pytest.mark.parametrize("flag,expected", [([], "owner"), (["--by", "main"], "main")])
def test_spec_check_answer_stores_by(tmp_path, monkeypatch, flag, expected):
    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    st = machine.run_next(cfg, personas, "7")
    assert st["question"]["spec_questions"]
    ans = tmp_path / "spec-ans.md"
    ans.write_text("1. wording: clarify text\n", encoding="utf-8")
    assert main(["answer", "7", "--file", str(ans), *flag], cfg=cfg, personas=personas) == 0
    (rec,) = state.load(cfg, "7")["records"]["answers"]
    assert set(rec) == {"file", "case", "time", "by"}
    assert rec["by"] == expected and rec["case"] == 2


# --- AC 2: Gate result ---


def test_record_gate_f0_is_pass_even_with_blocking_review(tmp_path, monkeypatch):
    cfg, personas, _ = start(tmp_path, monkeypatch)
    assert main(["record", "7", "gate", "--host-passed", "10", "--host-failed", "0",
                 "--review", CR_BLOCK, "--reviewer", "REWORK", "--mutants", "3/3"],
                cfg=cfg, personas=personas) == 0
    (entry,) = state.load(cfg, "7")["records"]["gates"]
    assert entry["result"] == "pass"


def test_record_gate_f_gt0_is_fail_even_with_clean_review(tmp_path, monkeypatch):
    cfg, personas, _ = start(tmp_path, monkeypatch)
    assert main(["record", "7", "gate", "--host-passed", "8", "--host-failed", "2",
                 "--review", CR_CLEAN, "--reviewer", "CLOSE", "--mutants", "3/3"],
                cfg=cfg, personas=personas) == 0
    (entry,) = state.load(cfg, "7")["records"]["gates"]
    assert entry["result"] == "fail"


def test_wb_gate_pass_records_result_pass(tmp_path, monkeypatch):
    g = Gate(tmp_path, monkeypatch)
    assert main(["gate", "7", "--foreground"], cfg=g.cfg, personas=g.personas) == 0
    (entry,) = g.state()["records"]["gates"]
    assert entry["result"] == "pass"


# --- AC 3: Repository ---


def test_intake_without_repo_stores_default_and_status_shows_repo_default(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(doctor, "problems", lambda *a, **k: [])
    assert main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas) == 0
    st = state.load(cfg, "7")
    assert st["work"]["repo"] == "default" and st["work"]["url"] is None
    assert deliver.repo_key(st) == "default"
    capsys.readouterr()
    assert main(["status", "7"], cfg=cfg, personas=personas) == 0
    first = capsys.readouterr().out.splitlines()[0]
    assert " repo=default" in first


def test_amendment_without_repo_keeps_named_and_turns_null_or_missing_into_default(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    cfg["repos"] = {"widget": "https://github.com/example/widget.git"}
    monkeypatch.setattr(doctor, "problems", lambda *a, **k: [])
    assert main(["intake", str(SPEC), "--id", "7", "--repo", "widget"], cfg=cfg, personas=personas) == 0
    st = state.load(cfg, "7")
    st.update(status="waiting", question={"case": 2, "text": "q", "run_folder": None})
    state.save(cfg, st)
    assert main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas) == 0
    assert (state.load(cfg, "7")["work"]["repo"], state.load(cfg, "7")["work"]["url"]) == (
        "widget", "https://github.com/example/widget.git")

    for mode in ("null", "missing"):
        item_id = f"8{mode[0]}"
        assert main(["intake", str(SPEC), "--id", item_id], cfg=cfg, personas=personas) == 0
        st = state.load(cfg, item_id)
        if mode == "null":
            st["work"]["repo"] = None
        else:
            del st["work"]["repo"]
        st.update(status="waiting", question={"case": 2, "text": "q", "run_folder": None})
        state.save(cfg, st)
        assert main(["intake", str(SPEC), "--id", item_id], cfg=cfg, personas=personas) == 0
        w = state.load(cfg, item_id)["work"]
        assert w["repo"] == "default" and w["url"] is None


def test_summary_labels_default_and_null_as_workbench():
    start_t = dt.datetime(2026, 11, 16, 0, 0, tzinfo=dt.timezone.utc)
    end_t = start_t + dt.timedelta(days=1)
    merged = [
        {"id": "1", "tier": "Low", "work": {"repo": "default"}, "_counters": []},
        {"id": "2", "tier": "Low", "work": {"repo": None}, "_counters": []},
        {"id": "3", "tier": "Low", "work": {"repo": "widget"}, "_counters": []},
    ]
    lines, _ = summary.window(merged, merged, [], [], start_t, end_t, "day")
    assert "workbench " in lines[0] and ">2</a>" in lines[0]
    assert "widget " in lines[0] and ">1</a>" in lines[0]
    assert "default " not in lines[0]


# --- AC 4: Role replies (codex reply.txt) ---


def _codex_run(tmp_path, monkeypatch, evs: list[dict], prompt: str | None = None):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text(
        prompt or "The last line of your reply is exactly\n\n```\nCODE-REVIEW: <n> findings (<c> critical, <h> high, <m> medium, <l> low)\n```\n",
        encoding="utf-8",
    )
    runner_fakes.install(monkeypatch, tmp_path, "codex")
    runner_fakes.output(monkeypatch, tmp_path, "".join(json.dumps(e) + "\n" for e in evs))
    cfg = {"runners": {"cx": {"adapter": "codex", "model": "test-model-a", "sandbox": "read-only"}}}
    out = tmp_path / "run"
    c = run_step(work, prompt_file, 60, "cx", out, cfg=cfg)
    return out, c


def test_codex_reply_txt_holds_only_the_last_message(tmp_path, monkeypatch):
    first = "[Critical] Certain draft.py:1 - draft finding"
    second = "[High] Certain a.py:1 - real\n\nCODE-REVIEW: 1 findings (0 critical, 1 high, 0 medium, 0 low)"
    evs = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "i0", "type": "agent_message", "text": first}},
        {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": second}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5}},
    ]
    out, c = _codex_run(tmp_path, monkeypatch, evs)
    assert c["status"] == "OK"
    assert (out / "reply.txt").is_file()
    assert (out / "reply.txt").read_text(encoding="utf-8") == second
    assert first not in (out / "reply.txt").read_text(encoding="utf-8")


def test_codex_no_message_writes_no_reply_txt(tmp_path, monkeypatch):
    evs = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "i0", "type": "reasoning", "text": "thinking"}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 0}},
    ]
    out, c = _codex_run(tmp_path, monkeypatch, evs)
    assert c["status"] == "INVALID"
    assert not (out / "reply.txt").exists()


def test_codex_grade_read_from_reply_txt_matches_stdout_path(tmp_path, monkeypatch):
    second = ("[High] Certain a.py:1 - x\n[Medium] Likely b.py:2 - y\n"
              "CODE-REVIEW: 2 findings (0 critical, 1 high, 1 medium, 0 low)")
    evs = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "i0", "type": "agent_message", "text": "[Critical] Certain z.py:1 - draft"}},
        {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": second}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5}},
    ]
    out, c = _codex_run(tmp_path, monkeypatch, evs)
    step = {"run_folder": str(out), "last_line": c["last_line"]}
    assert machine.reply_path(step).endswith("reply.txt")
    from_reply = machine.review_fields("second-reviewer", step)
    assert from_reply == {
        "findings": {"critical": 0, "high": 1, "medium": 1, "low": 0},
        "grades": {"certain": 1, "likely": 1, "unlikely": 0, "contrived": 0, "ungraded": 0},
    }
    (out / "reply.txt").unlink()
    assert machine.reply_path(step).endswith("stdout.txt")
    assert machine.review_fields("second-reviewer", step) == from_reply


# --- AC 5: Ask event ---


def _notify_cfg(tmp_path, *, pester_on: bool = False) -> dict:
    cfg, _ = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
    cfg["notify"] = {**cfg["notify"], "command": ["unused"], "page_url": "https://pages.example.invalid/wb/",
                     "quiet": "22:00-06:30"}
    cfg["pester"] = {**cfg["pester"], "enabled": pester_on, "quiet": "23:00-06:00"}
    state.home(cfg).mkdir(parents=True, exist_ok=True)
    return cfg


def _at(hour: int, minute: int = 0, day: int = 16) -> dt.datetime:
    return dt.datetime(2026, 11, day, hour, minute, tzinfo=ZoneInfo("America/North_Dakota/Center")).astimezone(dt.timezone.utc)


def _stamp(t: dt.datetime) -> str:
    return t.isoformat(timespec="seconds").replace("+00:00", "Z")


def test_notify_first_wait_push_writes_ask_and_ask_is_quiet(tmp_path, monkeypatch):
    cfg = _notify_cfg(tmp_path)
    pushes = []
    monkeypatch.setattr(notify, "send", lambda cmd, push: pushes.append(push))
    assert notify.run(cfg, _at(8)) == (0, 0, 0)
    k = events.key(2, "Which option?")
    events.append(cfg, "wait", "7", case=2, text="Which option?", key=k, time=_stamp(_at(9)))
    events.append(cfg, "stop", "8", text="stopped", key="stopk", time=_stamp(_at(9)))
    events.append(cfg, "ready", "9", tier="High", time=_stamp(_at(9)))
    assert notify.run(cfg, _at(9, 2)) == (3, 0, 0)
    asks = [e for e in _events(cfg) if e["kind"] == "ask"]
    assert len(asks) == 1
    assert (asks[0]["item"], asks[0]["case"], asks[0]["key"], asks[0]["via"]) == ("7", 2, k, "notify")
    assert "ask" in notify.QUIET_KINDS
    # next notify run skips the ask event silently (no FYI, no push)
    assert notify.run(cfg, _at(9, 4)) == (0, 0, 0)
    assert json.loads((state.home(cfg) / notify.STATE).read_text(encoding="utf-8"))["fyi"] == []


def test_notify_held_and_failed_push_write_no_ask(tmp_path, monkeypatch):
    cfg = _notify_cfg(tmp_path)
    pushes = []
    monkeypatch.setattr(notify, "send", lambda cmd, push: pushes.append(push))
    assert notify.run(cfg, _at(8)) == (0, 0, 0)
    # held by quiet hours (23:00 is inside 22:00-06:30)
    events.append(cfg, "wait", "7", case=2, text="Late?", key=events.key(2, "Late?"), time=_stamp(_at(23)))
    assert notify.run(cfg, _at(23, 2)) == (0, 1, 0)
    assert [e for e in _events(cfg) if e["kind"] == "ask"] == []
    # failed send outside quiet hours writes no ask
    monkeypatch.setattr(notify, "send", lambda cmd, push: "the command exited 1")
    events.append(cfg, "wait", "8", case=2, text="Fail?", key=events.key(2, "Fail?"), time=_stamp(_at(9, 0, 17)))
    with pytest.raises(notify.Failed):
        notify.run(cfg, _at(9, 2, 17))
    assert [e for e in _events(cfg) if e["kind"] == "ask"] == []


def test_pester_first_wait_push_writes_ask_and_repeat_or_ready_or_fail_writes_none(tmp_path, monkeypatch):
    cfg = _notify_cfg(tmp_path, pester_on=True)
    pushes = []
    monkeypatch.setattr(notify, "send", lambda cmd, push: pushes.append(push))
    assert pester.run(cfg, _at(8)) == (0, 0)
    # open wait item 7 and High ready item 9
    st7 = state.new("7")
    st7.update(status="waiting", tier="Medium", question={"case": 2, "text": "Which?", "run_folder": None})
    state.save(cfg, st7)
    st9 = state.new("9")
    st9.update(status="ready", tier="High")
    state.save(cfg, st9)
    k7 = events.key(2, "Which?")
    events.append(cfg, "wait", "7", case=2, text="Which?", key=k7, time=_stamp(_at(9)))
    events.append(cfg, "ready", "9", tier="High", time=_stamp(_at(9)))
    assert pester.run(cfg, _at(9, 1)) == (1, 0)
    asks = [e for e in _events(cfg) if e["kind"] == "ask"]
    assert len(asks) == 1
    assert (asks[0]["item"], asks[0]["case"], asks[0]["key"], asks[0]["via"]) == ("7", 2, k7, "pester")
    # repeat push 35 min later writes no second ask
    assert pester.run(cfg, _at(9, 36)) == (1, 0)
    assert len([e for e in _events(cfg) if e["kind"] == "ask"]) == 1
    # failed send for a new wait writes no ask
    st10 = state.new("10")
    st10.update(status="waiting", tier="Medium", question={"case": 3, "text": "Approve?", "run_folder": None})
    state.save(cfg, st10)
    events.append(cfg, "wait", "10", case=3, text="Approve?", key=events.key(3, "Approve?"), time=_stamp(_at(10)))
    monkeypatch.setattr(notify, "send", lambda cmd, push: "the command exited 1")
    with pytest.raises(notify.Failed):
        pester.run(cfg, _at(10, 1))
    assert len([e for e in _events(cfg) if e["kind"] == "ask"]) == 1


def test_ask_append_failure_warns_and_keeps_push_sent(tmp_path, monkeypatch, capsys):
    cfg = _notify_cfg(tmp_path)
    pushes = []
    monkeypatch.setattr(notify, "send", lambda cmd, push: pushes.append(push))
    assert notify.run(cfg, _at(8)) == (0, 0, 0)
    events.append(cfg, "wait", "7", case=2, text="Q?", key=events.key(2, "Q?"), time=_stamp(_at(9)))
    real_open = os.open

    def fail_append(path, flags, *a, **k):
        if Path(path).name == events.FILE and (flags & os.O_APPEND):
            raise PermissionError("read-only")
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", fail_append)
    assert notify.run(cfg, _at(9, 2)) == (1, 0, 0)
    assert len(pushes) == 1
    assert "the ask event of item 7 was not written" in capsys.readouterr().err


# --- AC 7: Config ado.defect_tag ---


def _defect_items(tmp_path, item_id: str = "100", source_id: str = "99"):
    cfg, personas = make_cfg(tmp_path)
    src = state.new(source_id)
    src["records"]["merge"] = {"sha": SHA, "time": "2026-11-16T12:00:00Z", "by": "main"}
    state.save(cfg, src)
    st = state.new(item_id)
    state.save(cfg, st)
    return cfg, personas


@pytest.mark.parametrize("bad", ["", " ", " x", "x ", "x" * 101, "a;b", "a\nb", "a\rb", 123, True, None, ["x"]])
def test_bad_defect_tag_is_usage_error_exit_2_before_any_write(tmp_path, capsys, bad):
    cfg, personas = _defect_items(tmp_path)
    cfg["ado"] = {"enabled": False, "defect_tag": bad}
    st_path = state.item_dir(cfg, "100") / "state.json"
    ev_path = state.home(cfg) / events.FILE
    before_st = st_path.read_bytes()
    before_ev = ev_path.read_bytes() if ev_path.exists() else None
    code = main(["record", "100", "defect", "--source", "99", "--note", "escaped bug"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 2 and out == ""
    assert ("the config key ado.defect_tag must be 1 tag of 1 to 100 characters with no ;:"
            " see config/workbench.example.toml") in err
    assert st_path.read_bytes() == before_st
    assert (ev_path.read_bytes() if ev_path.exists() else None) == before_ev


def test_example_config_lists_ado_defect_tag():
    text = (ROOT / "config" / "workbench.example.toml").read_text(encoding="utf-8")
    ado_block = text.split("# [ado]\n", 1)[1].split("\n[state]", 1)[0]
    assert '# defect_tag = "escaped-defect"' in ado_block.splitlines()


# --- AC 6: Defect tag ---


class _TagAdo:
    def __init__(self):
        self.items: dict[str, dict] = {}
        self.requests: list[tuple[str, str, list | None]] = []
        self.fail_method: dict[str, int] = {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code: int, body: bytes):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self, method: str):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                fake.requests.append((method, self.path, body))
                if method in fake.fail_method:
                    return self._send(fake.fail_method[method], b'{"message": "boom"}')
                m = re.fullmatch(r"/example/Example%20Project/_apis/wit/workitems/([0-9]+)\?api-version=7\.1", self.path)
                item = fake.items.get(m.group(1)) if m else None
                if item is None:
                    return self._send(404, b'{"message": "not found"}')
                if method == "PATCH":
                    test_op, add_op = body
                    if test_op != {"op": "test", "path": "/rev", "value": item["rev"]}:
                        return self._send(412, b'{"message": "rev mismatch"}')
                    assert add_op["op"] == "add" and add_op["path"] == "/fields/System.Tags"
                    item["tags"] = add_op["value"]
                    item["rev"] += 1
                fields = {"System.State": "New"}
                if "tags" in item:
                    fields["System.Tags"] = item["tags"]
                self._send(200, json.dumps({"id": int(m.group(1)), "rev": item["rev"], "fields": fields}).encode())

            def do_GET(self):
                self._handle("GET")

            def do_PATCH(self):
                self._handle("PATCH")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _ado_env(tmp_path, monkeypatch, item_id: str = "100", *, enabled: bool = True, defect_tag: str | None = None):
    cfg, personas = _defect_items(tmp_path, item_id=item_id)
    tok = tmp_path / "ado-tok"
    tok.write_text("-".join(["tok", "945", "val"]) + "\n", encoding="utf-8")
    os.chmod(tok, 0o600)
    ado_cfg = {
        "enabled": enabled,
        "org_url": "https://dev.azure.com/example/",
        "project": "Example Project",
        "token_file": str(tok),
        "timeout_seconds": 5,
    }
    if defect_tag is not None:
        ado_cfg["defect_tag"] = defect_tag
    cfg["ado"] = ado_cfg
    fake = _TagAdo()
    monkeypatch.setattr(ado, "_connect", lambda timeout: http.client.HTTPConnection("127.0.0.1", fake.port, timeout=timeout))
    return cfg, personas, fake


def test_defect_tag_added_default_and_custom(tmp_path, monkeypatch, capsys):
    cfg, personas, fake = _ado_env(tmp_path, monkeypatch, "100")
    try:
        fake.items["100"] = {"rev": 3, "tags": "bug; ui"}
        code = main(["record", "100", "defect", "--source", "99", "--note", "missed edge"], cfg=cfg, personas=personas)
        out, err = capsys.readouterr()
        assert (code, out, err) == (0, "WB: RECORD OK 100 defect\n", "")
        assert state.load(cfg, "100")["records"]["defects"][-1]["source"] == "99"
        assert [e["kind"] for e in _events(cfg)] == ["escaped_defect"]
        assert [(m, b) for m, _, b in fake.requests] == [
            ("GET", None),
            ("PATCH", [{"op": "test", "path": "/rev", "value": 3},
                       {"op": "add", "path": "/fields/System.Tags", "value": "bug; ui; escaped-defect"}]),
        ]
        # custom defect_tag on item with no existing tags
        st101 = state.new("101")
        state.save(cfg, st101)
        cfg["ado"]["defect_tag"] = "custom-escape"
        fake.items["101"] = {"rev": 1}
        fake.requests.clear()
        assert main(["record", "101", "defect", "--source", "99", "--note", "another"], cfg=cfg, personas=personas) == 0
        assert fake.items["101"]["tags"] == "custom-escape"
    finally:
        fake.close()


def test_defect_tag_already_there_makes_no_patch(tmp_path, monkeypatch, capsys):
    cfg, personas, fake = _ado_env(tmp_path, monkeypatch, "100")
    try:
        fake.items["100"] = {"rev": 2, "tags": "alpha; Escaped-Defect; beta"}
        code = main(["record", "100", "defect", "--source", "99", "--note", "dup"], cfg=cfg, personas=personas)
        out, err = capsys.readouterr()
        assert (code, out, err) == (0, "WB: RECORD OK 100 defect\n", "")
        assert [m for m, _, _ in fake.requests] == ["GET"]
        assert [e["kind"] for e in _events(cfg)] == ["escaped_defect"]
    finally:
        fake.close()


def test_defect_tag_failure_writes_one_ado_failed_and_keeps_exit_and_output(tmp_path, monkeypatch, capsys):
    cfg, personas, fake = _ado_env(tmp_path, monkeypatch, "100")
    try:
        fake.items["100"] = {"rev": 2, "tags": "alpha"}
        fake.fail_method["PATCH"] = 500
        code = main(["record", "100", "defect", "--source", "99", "--note", "fail case"], cfg=cfg, personas=personas)
        out, err = capsys.readouterr()
        assert (code, out, err) == (0, "WB: RECORD OK 100 defect\n", "")
        assert len(state.load(cfg, "100")["records"]["defects"]) == 1
        evs = _events(cfg)
        assert [e["kind"] for e in evs] == ["escaped_defect", "ado_failed"]
        failed = evs[1]
        assert failed["item"] == "100" and failed["transition"] == "defect_tag" and failed["reason"] == "HTTP 500"
    finally:
        fake.close()


@pytest.mark.parametrize("item_id,enabled", [("100", False), ("100a", True)])
def test_defect_tag_ado_off_and_part_id_make_no_call_and_no_event(tmp_path, monkeypatch, capsys, item_id, enabled):
    cfg, personas, fake = _ado_env(tmp_path, monkeypatch, item_id, enabled=enabled)
    try:
        code = main(["record", item_id, "defect", "--source", "99", "--note", "no ado"], cfg=cfg, personas=personas)
        out, err = capsys.readouterr()
        assert (code, out, err) == (0, f"WB: RECORD OK {item_id} defect\n", "")
        assert fake.requests == []
        assert [e["kind"] for e in _events(cfg)] == ["escaped_defect"]
    finally:
        fake.close()


# --- AC 8: The docs ---


def test_docs_describe_new_record_fields_codex_reply_ask_and_defect_tag():
    wb_readme = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    rows = {line.split("|")[1].strip(): line for line in wb_readme.splitlines() if line.startswith("| `")}
    assert '"default"' in rows["`intake`"] and "work.repo" in rows["`intake`"]
    assert '{"file", "case", "time", "by"}' in rows["`answer`"]
    assert "`by`" in rows["`rework`"]
    assert '`{"kind": "high", "spec_sha256", "spec_bytes", "time"}`' in rows["`approve`"]
    assert '"by": "owner"' in rows["`approve`"]
    assert '"result"' in rows["`record`"] and "ado.defect_tag" in rows["`record`"] and "`defect_tag`" in rows["`record`"]
    assert "`ask`" in rows["`notify`"] and "`via`" in rows["`notify`"]
    assert "`ask`" in rows["`notify`"].split("**FYI**", 1)[1]
    assert "`ask`" in rows["`pester`"] and "`via`" in rows["`pester`"]
    folder_sec = wb_readme.split("\n## The item folder\n", 1)[1].split("\n## ", 1)[0]
    assert "Codex" in folder_sec and "`reply.txt`" in folder_sec
    assert '"by"' in folder_sec and '"result"' in folder_sec and '"default"' in folder_sec
    runner_readme = (ROOT / "runner" / "README.md").read_text(encoding="utf-8")
    reply_line = next(ln for ln in runner_readme.splitlines() if ln.startswith("- `reply.txt`:"))
    assert "`codex`" in reply_line and "last completed message" in reply_line
    assert "ask (case, key, via)" in events.__doc__
    assert "ask (case, key, via)" in cli.__doc__







