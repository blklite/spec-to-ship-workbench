"""the MCP server over the wb command (wb/mcp.py). JSON-RPC 2.0
over stdio, 1 message for each line; 4 tools, each the wb command of the same
name; no approve tool; each error is 1 line with no path outside the item
folder."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

import pytest

from conftest import ROOT
from wb import machine, mcp, run, state
from wb.cli import main
from wb_fakes import GOOD_SPEC_TEXT, HEAD, start

GO = "SPEC-CHECK 7: GO"
READY = "BUILD: READY " + HEAD
REWORK = "[High] Certain a.py:1 - a wrong field (blocking)\nREVIEW: REWORK - 1 blocking"
CR_CLEAN = "CODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fake", "version": "1"}}}


@pytest.fixture
def item(tmp_path, monkeypatch):
    return start(tmp_path, monkeypatch)


@pytest.fixture
def spawned(monkeypatch):
    calls = []
    monkeypatch.setattr(run, "spawn", lambda argv, log: calls.append((argv, log)))
    return calls


def client(argv: list[str], messages: list, cwd=ROOT) -> list[dict]:
    """A fake client: the messages through the pipes, 1 for each line; the reply lines."""
    lines = "".join((m if isinstance(m, str) else json.dumps(m)) + "\n" for m in messages)
    p = subprocess.run(argv, input=lines, capture_output=True, text=True, cwd=cwd, timeout=60)
    assert p.returncode == 0, p.stderr
    return [json.loads(x) for x in p.stdout.splitlines()]


def tool(cfg, personas, name, **args) -> tuple[str, bool]:
    reply = mcp.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                        "params": {"name": name, "arguments": args}}, cfg, personas)
    assert reply["id"] == 9 and len(reply["result"]["content"]) == 1
    return reply["result"]["content"][0]["text"], reply["result"]["isError"]


def cli(cfg, personas, capsys, *argv) -> str:
    capsys.readouterr()
    main(list(argv), cfg=cfg, personas=personas)
    return capsys.readouterr().out.rstrip("\n")


def snapshot(cfg) -> tuple:
    folder = state.item_dir(cfg, "7")
    return (folder / "state.json").read_bytes(), sorted(p.name for p in (folder / "answers").glob("*"))


def wait_at(item, case):
    cfg, personas, r = item
    if case == 1:
        st = state.load(cfg, "7")
        st["usd"] = 40.0
        state.save(cfg, st)
    else:
        r.add("spec-checker", GO).add("builder", READY).add("reviewer", REWORK).add("second-reviewer", CR_CLEAN)
        r.add("rework", "REWORK: DONE")
    st = machine.run_next(cfg, personas, "7")
    assert (st["status"], st["question"]["case"]) == ("waiting", case)
    return cfg, personas


# AC 1: the server


def test_initialize_gives_name_and_version():
    replies = client([sys.executable, "-m", "wb.mcp"],
                     [INIT, {"jsonrpc": "2.0", "method": "notifications/initialized"}])
    assert len(replies) == 1  # a notification gets no reply
    assert replies[0]["id"] == 1 and replies[0]["result"]["serverInfo"]["name"] == "wb"
    assert replies[0]["result"]["protocolVersion"] == "2025-06-18"
    assert "tools" in replies[0]["result"]["capabilities"]


def test_unknown_method_gives_jsonrpc_error():
    replies = client([sys.executable, "-m", "wb.mcp"],
                     [{"jsonrpc": "2.0", "id": 2, "method": "foo/bar"}, "{not json", "[]",
                      {"jsonrpc": "2.0", "method": "foo/baz"}, {"jsonrpc": "2.0", "id": 3, "method": "ping"}])
    assert [(r["id"], r["error"]["code"]) for r in replies] == [(2, -32601), (None, -32700), (None, -32600),
                                                                 (3, -32601)]
    assert not any("result" in r for r in replies)


def test_an_unknown_protocol_version_gets_the_newest():
    reply = mcp.handle({**INIT, "params": {"protocolVersion": "1999-01-01"}})
    assert reply["result"]["protocolVersion"] == mcp.VERSIONS[0]


@pytest.mark.parametrize("name", ["wb_approve", ["wb_status"], {"a": 1}, None])
def test_an_unknown_tool_is_a_jsonrpc_error(name):
    reply = mcp.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": name}})
    assert reply["error"]["code"] == -32602 and "result" not in reply


# AC 2: 4 tools


def test_tools_list_is_exactly_the_4_tools():
    tools = mcp.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/list"})["result"]["tools"]
    assert {t["name"]: t["inputSchema"]["required"] for t in tools} == {
        "wb_status": [], "wb_intake": ["id", "spec"], "wb_answer": ["id", "answer"], "wb_rework": ["id", "answer"],
        "wb_run_next": ["id"], "wb_wait": ["ids"]}
    for t in tools:
        assert t["inputSchema"]["type"] == "object" and t["description"]
        optional = {"wb_status": {"id"}, "wb_intake": {"repo"}, "wb_answer": {"by"},
                    "wb_wait": {"seconds"}}.get(t["name"], set())
        assert set(t["inputSchema"]["properties"]) == {*t["inputSchema"]["required"], *optional}


# AC 3: the same behavior as the CLI


def test_wb_status_text_equals_cli(item, capsys):
    cfg, personas, _ = item
    assert tool(cfg, personas, "wb_status") == (cli(cfg, personas, capsys, "status"), False)
    assert tool(cfg, personas, "wb_status", id="7") == (cli(cfg, personas, capsys, "status", "7"), False)


def test_wb_intake_text_equals_cli(tmp_path, monkeypatch, capsys):
    from wb_fakes import make_cfg
    cfg, personas = make_cfg(tmp_path)
    spec = tmp_path / "spec.md"
    spec.write_text(GOOD_SPEC_TEXT, encoding="utf-8", newline="\n")
    assert tool(cfg, personas, "wb_intake", id="8", spec=GOOD_SPEC_TEXT) == (
        "NOTE: no ruling check is configured\nWB: INTAKE OK 8", False)
    assert cli(cfg, personas, capsys, "intake", str(spec), "--id", "9") == (
        "NOTE: no ruling check is configured\nWB: INTAKE OK 9")
    st8, st9 = state.load(cfg, "8"), state.load(cfg, "9")
    assert st8["spec"]["sha256"] == st9["spec"]["sha256"] and st8["stage"] == st9["stage"] == "spec-check"
    stored = state.item_dir(cfg, "8") / "specs"
    assert st8["spec"]["path"].startswith(str(stored) + os.sep)
    assert open(st8["spec"]["path"], encoding="utf-8").read() == GOOD_SPEC_TEXT


def test_wb_answer_text_equals_cli(item, tmp_path, monkeypatch, capsys):
    cfg, personas, r = item
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    r.add("spec-checker", GO).add("builder", "BUILD: BLOCKED - which colour?")
    machine.run_next(cfg, personas, "7")
    saved = snapshot(cfg)
    assert tool(cfg, personas, "wb_answer", id="7", answer="Blue.\n") == ("WB: ANSWER OK 7", False)
    st = state.load(cfg, "7")
    assert st["status"] == "running" and open(st["answers"][0], encoding="utf-8").read() == "Blue.\n"
    assert list(tmp.iterdir()) == []  # the temp file of the answer is gone
    (state.item_dir(cfg, "7") / "state.json").write_bytes(saved[0])  # the same state again, for the CLI
    answer = tmp_path / "answer.md"
    answer.write_text("Blue.\n", encoding="utf-8")
    assert cli(cfg, personas, capsys, "answer", "7", "--file", str(answer)) == "WB: ANSWER OK 7"


def test_wb_run_next_text_equals_cli(item, spawned, capsys):
    cfg, personas, r = item
    text, is_error = tool(cfg, personas, "wb_run_next", id="7")
    log = run.log_path(cfg, "7")
    assert (text, is_error) == (f"WB: STARTED 7 - log {log}", False)
    assert text == cli(cfg, personas, capsys, "run-next", "7")
    assert [argv for argv, _ in spawned] == [[sys.executable, "-m", "wb", "run-next", "7", "--foreground"]] * 2
    assert r.calls == []  # it returns at once: no step ran here
    st = state.load(cfg, "7")
    st.update(status="ready")
    state.save(cfg, st)
    assert tool(cfg, personas, "wb_run_next", id="7") == ("WB: READY 7", False)
    assert cli(cfg, personas, capsys, "run-next", "7") == "WB: READY 7"
    assert len(spawned) == 2  # not running: no child


def at_ready(cfg) -> None:
    st = state.load(cfg, "7")
    st.update(stage="delivery", status="ready")
    state.save(cfg, st)


@pytest.fixture
def temp(tmp_path, monkeypatch):
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def test_wb_rework_text_equals_cli(item, temp, tmp_path, capsys, monkeypatch):
    """wb_rework is wb rework --by main with the answer in a temp file."""
    cfg, personas, _ = item
    at_ready(cfg)
    saved = snapshot(cfg)[0]
    argvs = []
    real = mcp.cli.main
    monkeypatch.setattr(mcp.cli, "main", lambda argv, **k: (argvs.append(argv), real(argv, **k))[1])
    assert tool(cfg, personas, "wb_rework", id="7", answer="Repair it.\n") == ("WB: REWORK OK 7 round 1", False)
    assert argvs[0][:-1] == ["rework", "7", "--by", "main", "--file"]
    assert os.path.dirname(argvs[0][-1]) == str(temp)
    st = state.load(cfg, "7")
    assert (st["stage"], st["status"]) == ("rework", "running") and st["records"]["reworks"][0]["by"] == "main"
    assert open(st["answers"][0], encoding="utf-8", newline="").read() == "Repair it.\n"
    (state.item_dir(cfg, "7") / "state.json").write_bytes(saved)  # the same state again, for the CLI
    answer = tmp_path / "answer.md"
    answer.write_text("Repair it.\n", encoding="utf-8")
    assert cli(cfg, personas, capsys, "rework", "7", "--file", str(answer), "--by", "main") == "WB: REWORK OK 7 round 1"


def test_rework_removes_its_temp_file(item, temp):
    cfg, personas, _ = item
    assert tool(cfg, personas, "wb_rework", id="7", answer="Repair it.")[1]  # a running item: a refusal
    assert list(temp.iterdir()) == []
    at_ready(cfg)
    assert tool(cfg, personas, "wb_rework", id="7", answer="Repair it.") == ("WB: REWORK OK 7 round 1", False)
    assert list(temp.iterdir()) == []


def test_a_refused_rework_is_1_line(item, temp):
    cfg, personas, _ = item
    at_ready(cfg)
    before = snapshot(cfg)
    text, is_error = tool(cfg, personas, "wb_rework", id="7", answer=" \n ")
    assert (text, is_error) == ("WB: REWORK REFUSE 7 - the answer is empty", True)
    assert_one_line(text, cfg, "7")
    assert snapshot(cfg) == before and list(temp.iterdir()) == []


def test_cli_output_does_not_reach_the_protocol_channel(item, capsys):
    cfg, personas, _ = item
    out = io.StringIO()
    mcp.serve(io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "wb_status", "arguments": {"id": "7"}}}) + "\n"),
              out, cfg, personas)
    assert len(out.getvalue().splitlines()) == 1 and capsys.readouterr().out == ""


# AC 4: no approval path


def test_no_tool_name_holds_approve():
    names = [t["name"] for t in mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]]
    assert not [n for n in names if any(w in n for w in ("approve", "merge", "shell", "exec"))]


def test_answer_on_budget_stop_is_error_and_state_unchanged(item):
    cfg, personas = wait_at(item, 1)
    before = snapshot(cfg)
    text, is_error = tool(cfg, personas, "wb_answer", id="7", answer="go on")
    assert is_error and text == ("WB: ANSWER REFUSE 7 - the budget is spent: raise the limits in the spec,"
                                 " then run wb intake again")
    assert snapshot(cfg) == before


def test_answer_on_a_running_item_is_error_and_state_unchanged(item):
    cfg, personas, _ = item
    text, is_error = tool(cfg, personas, "wb_answer", id="7", answer="go on")
    assert is_error and text.startswith("WB: ANSWER REFUSE 7 - item 7 does not wait")
    assert state.load(cfg, "7")["status"] == "running" and not (state.item_dir(cfg, "7") / "answers").exists()


def test_answer_on_a_high_tier_wait_is_error(tmp_path, monkeypatch):
    high = GOOD_SPEC_TEXT.replace("**Tier:** Medium", "**Tier:** High")
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=high)
    r.add("spec-checker", GO)
    assert machine.run_next(cfg, personas, "7")["question"]["case"] == 3
    before = (state.item_dir(cfg, "7") / "state.json").read_bytes()
    assert tool(cfg, personas, "wb_answer", id="7", answer="approved") == (
        "WB: ANSWER REFUSE 7 - case 3 waits for wb approve 7 high", True)
    assert (state.item_dir(cfg, "7") / "state.json").read_bytes() == before


def test_answer_on_a_round_limit_wait_is_error_and_state_unchanged(item):
    cfg, personas = wait_at(item, 4)
    before = snapshot(cfg)
    text, is_error = tool(cfg, personas, "wb_answer", id="7", answer="merge it anyway")
    assert is_error and text == ("WB: ANSWER REFUSE 7 - case 4 (the round limit) waits for the owner"
                                 " at the host terminal")
    assert snapshot(cfg) == before


def specs(cfg) -> list[str]:
    return sorted(p.name for p in (state.item_dir(cfg, "7") / "specs").glob("*"))


def assert_intake_refused(cfg, personas, spec, case, why):
    before, files = snapshot(cfg), specs(cfg)
    assert tool(cfg, personas, "wb_intake", id="7", spec=spec) == (
        f"WB: INTAKE REFUSE 7 - case {case} ({why}) waits for the owner at the host terminal", True)
    assert snapshot(cfg) == before and specs(cfg) == files


def test_intake_on_budget_stop_is_error_and_state_unchanged(item):
    cfg, personas = wait_at(item, 1)  # a front end must not raise the limits
    assert_intake_refused(cfg, personas, GOOD_SPEC_TEXT.replace("$40", "$4000"), 1, "the budget stop")


def test_intake_on_a_high_tier_wait_is_error_and_state_unchanged(tmp_path, monkeypatch):
    high = GOOD_SPEC_TEXT.replace("**Tier:** Medium", "**Tier:** High")
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=high)
    r.add("spec-checker", GO)
    assert machine.run_next(cfg, personas, "7")["question"]["case"] == 3
    assert_intake_refused(cfg, personas, GOOD_SPEC_TEXT, 3, "the High tier wait")  # Low or Medium: no approval


def test_intake_on_a_round_limit_wait_is_error_and_state_unchanged(item):
    cfg, personas = wait_at(item, 4)
    assert_intake_refused(cfg, personas, GOOD_SPEC_TEXT, 4, "the round limit")


def test_intake_on_a_case_2_wait_amends_the_spec(item):
    cfg, personas, r = item
    r.add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    assert machine.run_next(cfg, personas, "7")["question"]["case"] == 2
    amended = GOOD_SPEC_TEXT + "\nThe answer.\n"
    assert tool(cfg, personas, "wb_intake", id="7", spec=amended) == (
        "NOTE: no ruling check is configured\nWB: INTAKE OK 7", False)
    st = state.load(cfg, "7")
    assert (st["status"], st["stage"]) == ("running", "spec-check")
    assert open(st["spec"]["path"], encoding="utf-8").read() == amended


# AC 5: errors


def assert_one_line(text, cfg, item_id=None):
    assert "\n" not in text and "Traceback" not in text and text
    if item_id:
        text = text.replace(str(state.item_dir(cfg, item_id)), "")
    for outside in (str(ROOT), cfg["state"]["home"], cfg["work"]["home"], os.path.expanduser("~")):
        assert outside not in text


@pytest.mark.parametrize("bad", ["../x", "-x", "a/b", "", "x" * 65])
@pytest.mark.parametrize("name", ["wb_status", "wb_intake", "wb_answer", "wb_rework", "wb_run_next"])
def test_bad_id_is_error(item, name, bad):
    cfg, personas, _ = item
    args = {"id": bad, "spec": GOOD_SPEC_TEXT, "answer": "x"}
    args = {k: v for k, v in args.items() if k in mcp.SCHEMAS[name]["properties"]}
    text, is_error = tool(cfg, personas, name, **args)
    assert is_error and text.startswith("wb: bad item id")
    assert_one_line(text, cfg)
    assert sorted(p.name for p in state.home(cfg).iterdir()) == ["7"]


@pytest.mark.parametrize("name,args,why", [
    ("wb_intake", {"id": "8"}, "wb_intake: the argument spec is missing"),
    ("wb_answer", {"answer": "x"}, "wb_answer: the argument id is missing"),
    ("wb_run_next", {}, "wb_run_next: the argument id is missing"),
    ("wb_status", {"id": 7}, "wb_status: the argument id must be a string"),
    ("wb_run_next", {"id": "7", "foreground": "yes"}, "wb_run_next: unknown argument foreground"),
])
def test_missing_key_is_error(item, spawned, name, args, why):
    cfg, personas, _ = item
    before = (state.item_dir(cfg, "7") / "state.json").read_bytes()
    assert tool(cfg, personas, name, **args) == (why, True)
    assert (state.item_dir(cfg, "7") / "state.json").read_bytes() == before and spawned == []


def test_null_arguments_are_no_arguments(item, capsys):
    cfg, personas, _ = item
    reply = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "wb_status", "arguments": None}}, cfg, personas)
    assert reply["result"]["content"][0]["text"] == cli(cfg, personas, capsys, "status")


def test_arguments_that_are_not_an_object_are_an_error(item):
    cfg, personas, _ = item
    reply = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "wb_status", "arguments": ["7"]}}, cfg, personas)
    assert reply["result"] == {"content": [{"type": "text", "text": "the arguments must be an object"}],
                               "isError": True}


def test_refused_intake_is_error(item):
    cfg, personas, _ = item
    bad = GOOD_SPEC_TEXT.replace("## Non-goals", "## Other").replace("**Tier:** Medium", "**Tier:** Huge")
    text, is_error = tool(cfg, personas, "wb_intake", id="8", spec=bad)
    assert is_error and text == ("WB: INTAKE REFUSE 8 - 2 problems: a section is missing: ## Non-goals;"
                                 " a bad tier: the Tier line must start with Low, Medium or High")
    assert not state.exists(cfg, "8")
    assert_one_line(text, cfg)


def test_a_refused_amendment_keeps_the_accepted_spec(item):
    cfg, personas, _ = item  # item 7 is running: a new intake is refused
    path = state.load(cfg, "7")["spec"]["path"]
    text, is_error = tool(cfg, personas, "wb_intake", id="7", spec=GOOD_SPEC_TEXT + "\nmore\n")
    assert is_error and text.startswith("WB: INTAKE REFUSE 7 - 1 problems: item 7 exists and does not wait")
    st = state.load(cfg, "7")
    assert st["spec"]["path"] == path
    assert hashlib.sha256(open(path, "rb").read()).hexdigest() == st["spec"]["sha256"]


def test_a_refused_amendment_of_a_waiting_item_keeps_its_spec_file(tmp_path):
    from wb_fakes import make_cfg
    cfg, personas = make_cfg(tmp_path)
    assert tool(cfg, personas, "wb_intake", id="8", spec=GOOD_SPEC_TEXT) == (
        "NOTE: no ruling check is configured\nWB: INTAKE OK 8", False)
    st = state.load(cfg, "8")
    st.update(status="waiting", question={"case": 2, "text": "x", "run_folder": None})
    state.save(cfg, st)
    text, is_error = tool(cfg, personas, "wb_intake", id="8", spec=GOOD_SPEC_TEXT.replace("## Story", "## Tale"))
    assert is_error and text.startswith("WB: INTAKE REFUSE 8 - 1 problems: a section is missing: ## Story")
    assert open(st["spec"]["path"], encoding="utf-8").read() == GOOD_SPEC_TEXT


def test_a_missing_item_gives_no_path_outside_its_folder(item):
    cfg, personas, _ = item
    text, is_error = tool(cfg, personas, "wb_status", id="9")
    assert is_error and text.startswith("wb: no state of item 9: ")
    assert_one_line(text, cfg, "9")


def test_a_config_error_gives_no_path(tmp_path):
    text, is_error = mcp.call("wb_status", {}, cfg=tmp_path / "nothing.toml", personas={})
    assert is_error and "\n" not in text and str(tmp_path) not in text and "<path>" in text


def test_an_internal_error_gives_no_traceback(item, monkeypatch, capsys):
    cfg, personas, _ = item
    from wb import status
    monkeypatch.setattr(status, "detail", lambda st: 1 / 0)
    text, is_error = tool(cfg, personas, "wb_status", id="7")
    assert is_error and text == "wb: wb_status failed: an internal error (the detail is on the stderr of the server)"
    assert "ZeroDivisionError" in capsys.readouterr().err


@pytest.mark.parametrize("code,stream", [(1, "out"), (2, "err")])
def test_a_command_error_is_1_line_with_no_outside_path(item, monkeypatch, code, stream):
    cfg, personas, _ = item
    outside = os.path.join(cfg["work"]["home"], "x")

    def fail(argv, cfg, personas):
        print(f"cannot read {outside}\nWB: STATUS REFUSE 7", file=getattr(sys, "std" + stream))
        return code
    monkeypatch.setattr(mcp.cli, "main", fail)
    text, is_error = tool(cfg, personas, "wb_status", id="7")
    assert is_error and text == "WB: STATUS REFUSE 7: cannot read <path>"
    assert_one_line(text, cfg, "7")


def test_paths_outside_the_item_folder_are_replaced(item):
    cfg, _, _ = item
    keep = str(state.item_dir(cfg, "7"))
    text = f"cannot read {keep}{os.sep}state.json:\n  [Errno 2] '/etc/x' in {keep}x, rounds 0/2 (D:\\x\\y)"
    assert mcp._one_line(text, cfg, "7") == (f"cannot read {keep}{os.sep}state.json: [Errno 2] '<path>' in <path>,"
                                             " rounds 0/2 (<path>)")


# a quoted path is redacted whole


@pytest.mark.parametrize("quoted", ["'/srv/shared space/private/config.toml'",
                                    '"/srv/shared space/private/config.toml"',
                                    "'C:\\srv\\shared space\\private\\config.toml'"])
def test_a_quoted_path_is_redacted_whole(item, quoted):
    cfg, _, _ = item
    text = mcp._one_line(f"cannot read {quoted}", cfg, "7")
    assert text == f"cannot read {quoted[0]}<path>{quoted[0]}"
    assert not [w for w in ("space", "private", "config.toml") if w in text]


def test_a_quoted_path_in_the_item_folder_is_kept(item):
    cfg, _, _ = item
    spec = str(state.item_dir(cfg, "7") / "specs" / "a b.md")
    assert mcp._one_line(f"cannot read '{spec}'", cfg, "7") == f"cannot read '{spec}'"


def test_a_quote_that_starts_in_the_item_folder_hides_each_other_path(item):
    cfg, _, _ = item
    spec = str(state.item_dir(cfg, "7") / "specs" / "a.md")
    assert mcp._one_line(f"cannot move '{spec} to /srv/private/x'", cfg, "7") == f"cannot move '{spec} to <path>'"


def test_an_unquoted_path_still_ends_at_white_space(item):
    cfg, _, _ = item
    assert mcp._one_line("cannot read /x y and '/z w", cfg, "7") == "cannot read <path> y and '<path> w"


# an item folder path with a space in it


def spaced(item) -> dict:
    """The item's config with the state home in a folder that has a space in its name."""
    cfg, _, _ = item
    return {**cfg, "state": {**cfg["state"], "home": str(state.home(cfg).parent / "shared space" / "state")}}


def test_a_quoted_path_in_an_item_folder_with_a_space_is_kept(item):
    cfg = spaced(item)
    text = f"cannot read '{state.item_dir(cfg, '7') / 'specs' / 'a.md'}'"
    assert " " in str(state.item_dir(cfg, "7")) and mcp._one_line(text, cfg, "7") == text


def test_a_kept_quote_with_a_space_hides_each_other_path(item):
    cfg = spaced(item)
    spec = str(state.item_dir(cfg, "7") / "specs" / "a.md")
    text = mcp._one_line(f"cannot read '{spec} /etc/passwd'", cfg, "7")
    assert text == f"cannot read '{spec} <path>'" and "/etc/passwd" not in text


def test_a_sibling_folder_with_a_space_is_not_kept(item):
    cfg = spaced(item)
    text = mcp._one_line(f"cannot read '{state.home(cfg) / '70' / 'x'}'", cfg, "7")
    assert text == "cannot read '<path>'" and f"state{os.sep}70" not in text


def test_a_sibling_folder_with_a_space_in_a_kept_quote_is_not_kept(item):
    cfg = spaced(item)
    spec, sibling = state.item_dir(cfg, "7") / "specs" / "a.md", state.home(cfg) / "70" / "x"
    text = mcp._one_line(f"cannot move '{spec} to {sibling}'", cfg, "7")
    assert text == f"cannot move '{spec} to <path>'" and f"state{os.sep}70" not in text


# the size limit is checked before the write


def padded(text: str, size: int) -> str:
    """The text with a Story line that makes it size bytes long."""
    return text.replace("## Rulings", "x" * (size - len(text.encode("utf-8")) - 2) + "\n\n## Rulings", 1)


def cli_intake(cfg, personas, capsys, tmp_path, text, item_id) -> str:
    """The text of a refused CLI intake, joined as a tool joins it."""
    spec = tmp_path / "cli-spec.md"
    spec.write_text(text, encoding="utf-8", newline="\n")
    *problems, last = cli(cfg, personas, capsys, "intake", str(spec), "--id", item_id).splitlines()
    return last + ": " + "; ".join(problems)


def test_an_oversized_spec_writes_no_file(tmp_path, capsys):
    from wb_fakes import make_cfg
    cfg, personas = make_cfg(tmp_path)
    big = padded(GOOD_SPEC_TEXT, cfg["specs"]["max_kb"] * 1024 + 1)
    text, is_error = tool(cfg, personas, "wb_intake", id="8", spec=big)
    assert is_error and text == "WB: INTAKE REFUSE 8 - 1 problems: the spec is 8.0 KB, above the limit of 8 KB"
    assert text == cli_intake(cfg, personas, capsys, tmp_path, big, "8")
    assert not (state.item_dir(cfg, "8") / "specs").exists() and not state.exists(cfg, "8")  # never written


def test_an_oversized_spec_gives_each_problem_as_the_cli(item, tmp_path, capsys):
    cfg, personas, _ = item  # item 7 is running: a new intake is refused
    big = padded(GOOD_SPEC_TEXT.replace("## Non-goals", "## Other"), cfg["specs"]["max_kb"] * 1024 + 1)
    files = specs(cfg)
    text, is_error = tool(cfg, personas, "wb_intake", id="7", spec=big)
    assert is_error and text.startswith("WB: INTAKE REFUSE 7 - 3 problems: the spec is 8.0 KB")
    assert text == cli_intake(cfg, personas, capsys, tmp_path, big, "7")
    assert specs(cfg) == files


def test_a_spec_of_exactly_max_kb_reaches_the_check(tmp_path):
    from wb_fakes import make_cfg
    cfg, personas = make_cfg(tmp_path)
    assert tool(cfg, personas, "wb_intake", id="8", spec=padded(GOOD_SPEC_TEXT, cfg["specs"]["max_kb"] * 1024)) == (
        "NOTE: no ruling check is configured\nWB: INTAKE OK 8", False)


# a refused intake leaves no new file


def test_a_refused_intake_removes_its_spec_file(tmp_path):
    from wb_fakes import make_cfg
    cfg, personas = make_cfg(tmp_path)
    text, is_error = tool(cfg, personas, "wb_intake", id="8", spec=GOOD_SPEC_TEXT.replace("## Non-goals", "## Other"))
    assert is_error and text == "WB: INTAKE REFUSE 8 - 1 problems: a section is missing: ## Non-goals"
    assert not list((state.item_dir(cfg, "8") / "specs").glob("*"))


def test_an_intake_that_fails_removes_its_spec_file(tmp_path, monkeypatch, capsys):
    from wb_fakes import make_cfg
    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(mcp.cli, "main", lambda argv, cfg, personas: 1 / 0)
    text, is_error = tool(cfg, personas, "wb_intake", id="8", spec=GOOD_SPEC_TEXT)
    assert is_error and text == "wb: wb_intake failed: an internal error (the detail is on the stderr of the server)"
    assert not list((state.item_dir(cfg, "8") / "specs").glob("*"))


def test_an_error_after_the_state_is_saved_keeps_the_spec_it_names(tmp_path, monkeypatch):
    from wb import tracker
    from wb_fakes import make_cfg
    cfg, personas = make_cfg(tmp_path)

    def fail(self, item_id, title, item_state):
        raise mcp.UsageError(f"the tracker already has item {item_id}")
    monkeypatch.setattr(tracker.LocalTracker, "create", fail)
    text, is_error = tool(cfg, personas, "wb_intake", id="8", spec=GOOD_SPEC_TEXT)
    assert is_error and text == "wb: the tracker already has item 8"
    st = state.load(cfg, "8")
    assert hashlib.sha256(open(st["spec"]["path"], "rb").read()).hexdigest() == st["spec"]["sha256"]


def test_the_same_spec_sent_twice_keeps_its_file(tmp_path):
    from wb_fakes import make_cfg
    cfg, personas = make_cfg(tmp_path)
    assert tool(cfg, personas, "wb_intake", id="8", spec=GOOD_SPEC_TEXT) == (
        "NOTE: no ruling check is configured\nWB: INTAKE OK 8", False)
    text, is_error = tool(cfg, personas, "wb_intake", id="8", spec=GOOD_SPEC_TEXT)
    assert is_error and text.startswith("WB: INTAKE REFUSE 8 - 1 problems: item 8 exists and does not wait")
    st = state.load(cfg, "8")
    assert hashlib.sha256(open(st["spec"]["path"], "rb").read()).hexdigest() == st["spec"]["sha256"]


def test_an_old_spec_sent_again_keeps_its_file(tmp_path):
    from wb_fakes import make_cfg
    cfg, personas = make_cfg(tmp_path)
    assert tool(cfg, personas, "wb_intake", id="8", spec=GOOD_SPEC_TEXT) == (
        "NOTE: no ruling check is configured\nWB: INTAKE OK 8", False)
    old = state.load(cfg, "8")["spec"]["path"]
    st = state.load(cfg, "8")
    st.update(status="waiting", question={"case": 2, "text": "x", "run_folder": None})
    state.save(cfg, st)
    assert tool(cfg, personas, "wb_intake", id="8", spec=GOOD_SPEC_TEXT + "\nmore\n") == (
        "NOTE: no ruling check is configured\nWB: INTAKE OK 8", False)
    text, is_error = tool(cfg, personas, "wb_intake", id="8", spec=GOOD_SPEC_TEXT)  # running now: refused
    assert is_error and state.load(cfg, "8")["spec"]["path"] != old
    assert open(old, encoding="utf-8").read() == GOOD_SPEC_TEXT


@pytest.mark.skipif(os.name != "posix", reason="a symbolic link")
def test_a_resolved_path_in_the_item_folder_is_kept(item):
    cfg, _, _ = item
    linked = state.home(cfg).parent / "linked"
    linked.symlink_to(state.home(cfg))
    cfg = {**cfg, "state": {**cfg["state"], "home": str(linked)}}  # intake names the spec by its resolved path
    resolved = str(state.item_dir(cfg, "7").resolve() / "specs" / "a.md")
    assert resolved != str(state.item_dir(cfg, "7") / "specs" / "a.md")
    assert mcp._one_line(f"x {resolved}", cfg, "7") == f"x {resolved}"


# AC 6: the entry script


@pytest.mark.skipif(os.name != "posix" or shutil.which("python3") is None, reason="a POSIX host with python3")
def test_wb_mcp_script_answers_initialize(tmp_path):
    script = ROOT / "scripts" / "wb-mcp"
    assert len(script.read_bytes().splitlines()) == 3 and b"\r" not in script.read_bytes()
    assert "exec python3 -m wb.mcp" in script.read_text(encoding="utf-8")
    link = tmp_path / "bin" / "wb-mcp"  # as ~/.local/bin/wb-mcp, run from outside the clone
    link.parent.mkdir()
    link.symlink_to(script)
    reply, = client([str(link)], [INIT], cwd=tmp_path)  # ssh runs it so: the shebang
    assert reply["id"] == 1 and reply["result"]["serverInfo"]["name"] == "wb"


@pytest.mark.skipif(os.name != "posix", reason="a POSIX host with bash")
def test_wb_mcp_script_puts_local_bin_first_on_path(tmp_path):
    """ssh gives a PATH without ~/.local/bin, where claude lives."""
    local_bin = tmp_path / "home" / ".local" / "bin"
    local_bin.mkdir(parents=True)
    stub = local_bin / "python3"
    stub.write_bytes(b'#!/bin/sh\necho "$PATH"\ncommand -v claude\npwd\n')
    (local_bin / "claude").write_bytes(b"#!/bin/sh\n")
    for f in (stub, local_bin / "claude"):
        f.chmod(0o755)
    link = tmp_path / "other" / "wb-mcp"  # the installer's form: a link in another folder
    link.parent.mkdir()
    link.symlink_to(ROOT / "scripts" / "wb-mcp")
    p = subprocess.run([str(link)], capture_output=True, text=True, cwd=tmp_path, timeout=60,
                       env={"HOME": str(tmp_path / "home"), "PATH": "/usr/bin:/bin"})
    path, claude, cwd = p.stdout.splitlines()
    assert path.split(":") == [str(local_bin), "/usr/bin", "/bin"]
    assert claude == str(local_bin / "claude")
    assert os.path.samefile(cwd, ROOT)


# the repository of an item


def test_the_intake_schema_has_repo_as_optional():
    schema = mcp.SCHEMAS["wb_intake"]
    assert schema["properties"]["repo"]["type"] == "string" and "repo" not in schema["required"]
    assert schema["required"] == ["id", "spec"]


def test_wb_intake_with_repo_gives_the_state_of_the_cli(tmp_path, capsys):
    from wb_fakes import make_cfg
    cfg, personas = make_cfg(tmp_path)
    cfg["repos"] = {"widget": "https://github.com/example/widget.git"}
    spec = tmp_path / "spec.md"
    spec.write_text(GOOD_SPEC_TEXT, encoding="utf-8", newline="\n")
    assert tool(cfg, personas, "wb_intake", id="8", spec=GOOD_SPEC_TEXT, repo="widget") == (
        "NOTE: no ruling check is configured\nWB: INTAKE OK 8", False)
    assert cli(cfg, personas, capsys, "intake", str(spec), "--id", "9", "--repo", "widget") == (
        "NOTE: no ruling check is configured\nWB: INTAKE OK 9")
    w8, w9 = state.load(cfg, "8")["work"], state.load(cfg, "9")["work"]
    assert (w8["repo"], w8["url"]) == (w9["repo"], w9["url"]) == ("widget", "https://github.com/example/widget.git")
    text, is_error = tool(cfg, personas, "wb_intake", id="10", spec=GOOD_SPEC_TEXT, repo="nope")
    assert is_error and text == ("WB: INTAKE REFUSE 10 - 1 problems: unknown repository 'nope':"
                                 " the config [repos] names widget")
    assert not state.exists(cfg, "10")


@pytest.mark.parametrize("bad", ["-x", "a b", "../x", "", "a;b", "--id=9"])
def test_wb_intake_with_a_bad_repo_is_an_error_with_no_state(tmp_path, bad):
    from wb_fakes import make_cfg
    cfg, personas = make_cfg(tmp_path)
    cfg["repos"] = {"widget": "https://github.com/example/widget.git"}
    text, is_error = tool(cfg, personas, "wb_intake", id="8", spec=GOOD_SPEC_TEXT, repo=bad)
    assert is_error and text.startswith("wb_intake: bad repo ")
    assert not state.item_dir(cfg, "8").exists()


# Rework 815 round 1, point 1: the by of an answer through MCP


def answer_events(cfg) -> list[dict]:
    from wb import events
    path = state.home(cfg) / events.FILE
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return [ev for ev in map(json.loads, lines) if ev["kind"] == "answer"]


@pytest.mark.parametrize("args, by", [({"by": "main"}, "main"), ({"by": "owner"}, "owner"), ({}, "owner")])
def test_wb_answer_passes_by_to_the_answer_event(item, args, by):
    cfg, personas, r = item
    r.add("spec-checker", GO).add("builder", "BUILD: BLOCKED - which colour?")
    machine.run_next(cfg, personas, "7")
    assert tool(cfg, personas, "wb_answer", id="7", answer="Blue.\n", **args) == ("WB: ANSWER OK 7", False)
    got = answer_events(cfg)
    assert len(got) == 1 and got[0]["item"] == "7" and got[0]["by"] == by


@pytest.mark.parametrize("bad", ["", "Main", "--by", "-x", "someone"])
def test_wb_answer_with_a_bad_by_is_an_error_and_state_unchanged(item, bad):
    cfg, personas, r = item
    r.add("spec-checker", GO).add("builder", "BUILD: BLOCKED - which colour?")
    machine.run_next(cfg, personas, "7")
    saved = snapshot(cfg)
    text, is_error = tool(cfg, personas, "wb_answer", id="7", answer="Blue.\n", by=bad)
    assert is_error and text == f"wb_answer: bad by {bad!r}: use main or owner"
    assert snapshot(cfg) == saved and answer_events(cfg) == []


def test_the_answer_schema_has_by_as_optional():
    schema = mcp.SCHEMAS["wb_answer"]
    assert schema["properties"]["by"]["type"] == "string" and "by" not in schema["required"]
    assert "main" in schema["properties"]["by"]["description"] and "owner" in schema["properties"]["by"]["description"]


def test_the_readme_row_of_wb_answer_names_by():
    row = next(x for x in (ROOT / "wb" / "README.md").read_text(encoding="utf-8").splitlines()
               if x.startswith("| `wb_answer` |"))
    assert "optional `by`" in row and "`main`" in row and "`owner`" in row and "--by" in row


# a front end clears no wait of case 1, 3 or 4, under the lock


def unpriced(item):
    """A real wait after an unpriced step: case 1 with no budget key."""
    from wb_fakes import ONE_DOLLAR, reply
    cfg, personas, r = item
    r.add("spec-checker", reply(GO, ONE_DOLLAR, model="fake-model"))
    st = machine.run_next(cfg, personas, "7")
    assert st["steps"][-1]["usd"] == "unpriced" and st["status"] == "waiting"
    assert st["question"]["case"] == 1 and "budget" not in st["question"]
    return cfg, personas


def high_wait(tmp_path, monkeypatch):
    cfg, personas, r = start(tmp_path, monkeypatch, spec_text=GOOD_SPEC_TEXT.replace("**Tier:** Medium",
                                                                                     "**Tier:** High"))
    r.add("spec-checker", GO)
    assert machine.run_next(cfg, personas, "7")["question"]["case"] == 3
    return cfg, personas


def owner_wait(kind, tmp_path, monkeypatch):
    if kind == "high":
        return high_wait(tmp_path, monkeypatch)
    item = start(tmp_path, monkeypatch)
    return unpriced(item) if kind == "unpriced" else wait_at(item, 4)


def full(cfg) -> tuple:
    """The snapshot with the events."""
    ev = state.home(cfg) / "events.jsonl"
    return snapshot(cfg), ev.read_bytes() if ev.exists() else None, specs(cfg)


HOST = "waits for the owner at the host terminal"
ANSWER_WHY = {"unpriced": f"case 1 (the budget stop) {HOST}", "round": f"case 4 (the round limit) {HOST}",
              "high": "case 3 waits for wb approve 7 high"}  # refusal() comes first and keeps its text
INTAKE_WHY = {"unpriced": f"case 1 (the budget stop) {HOST}", "round": f"case 4 (the round limit) {HOST}",
              "high": f"case 3 (the High tier wait) {HOST}"}


def test_answer_on_an_unpriced_wait_is_error_and_state_unchanged(item):
    cfg, personas = unpriced(item)
    before = full(cfg)
    assert tool(cfg, personas, "wb_answer", id="7", answer="go on") == (
        f"WB: ANSWER REFUSE 7 - case 1 (the budget stop) {HOST}", True)
    assert full(cfg) == before


@pytest.mark.parametrize("kind", ["unpriced", "round", "high"])
def test_answer_with_no_early_check_is_refused_under_the_lock(kind, tmp_path, monkeypatch):
    cfg, personas = owner_wait(kind, tmp_path, monkeypatch)
    monkeypatch.setattr(mcp, "_owner_wait", lambda *a: None)
    before = full(cfg)
    assert tool(cfg, personas, "wb_answer", id="7", answer="go on") == (f"WB: ANSWER REFUSE 7 - {ANSWER_WHY[kind]}",
                                                                        True)
    assert full(cfg) == before


def stale(cfg, monkeypatch, case):
    """The early check and the loads before the lock see a wait of case (None: no wait); under the lock, the
    state of now."""
    real = (state.item_dir(cfg, "7") / "state.json").read_bytes()
    st = state.load(cfg, "7")
    if case is None:
        st.update(status="running", question=None)
    else:
        st["question"] = {"case": case, "text": "which colour?"}
    state.save(cfg, st)
    lock = state.answer_lock

    def locked(c, item_id):
        (state.item_dir(cfg, "7") / "state.json").write_bytes(real)
        return lock(c, item_id)

    monkeypatch.setattr(state, "answer_lock", locked)
    return real


@pytest.mark.parametrize("seen", [2, None])
@pytest.mark.parametrize("kind", ["unpriced", "round", "high"])
def test_answer_on_a_stale_read_is_refused_under_the_lock(kind, seen, tmp_path, monkeypatch):
    cfg, personas = owner_wait(kind, tmp_path, monkeypatch)
    before = full(cfg)
    stale(cfg, monkeypatch, seen)
    assert tool(cfg, personas, "wb_answer", id="7", answer="go on") == (f"WB: ANSWER REFUSE 7 - {ANSWER_WHY[kind]}",
                                                                        True)
    assert full(cfg) == before


@pytest.mark.parametrize("question,why", [({"case": 9, "text": "x"}, f"case 9 {HOST}"),
                                          ({"text": "x"}, f"case unknown {HOST}"),
                                          ({"case": None, "text": "x"}, f"case unknown {HOST}"),
                                          (None, f"case unknown {HOST}")])
def test_the_cli_front_end_refuses_a_case_with_no_name(item, tmp_path, capsys, question, why):
    cfg, personas, _ = item
    st = state.load(cfg, "7")
    st.update(status="waiting", question=question)
    state.save(cfg, st)
    answer = tmp_path / "answer.md"
    answer.write_text("go on", encoding="utf-8")
    before = full(cfg)
    assert cli(cfg, personas, capsys, "answer", "7", "--front-end", "--file", str(answer)) == (
        f"WB: ANSWER REFUSE 7 - {why}")
    spec = tmp_path / "spec.md"
    spec.write_text(GOOD_SPEC_TEXT, encoding="utf-8")
    assert cli(cfg, personas, capsys, "intake", str(spec), "--id", "7", "--front-end") == (
        f"{why}\nWB: INTAKE REFUSE 7 - 1 problems")
    assert full(cfg) == before


@pytest.mark.parametrize("case", [[], [1], {}, {"n": 1}, True, 2.0, "2"])
def test_the_cli_front_end_refuses_a_case_that_is_not_an_integer(item, tmp_path, capsys, case):
    cfg, personas, _ = item
    st = state.load(cfg, "7")
    st.update(status="waiting", question={"case": case, "text": "x"})
    state.save(cfg, st)
    answer = tmp_path / "answer.md"
    answer.write_text("go on", encoding="utf-8")
    before = full(cfg)
    assert cli(cfg, personas, capsys, "answer", "7", "--front-end", "--file", str(answer)) == (
        f"WB: ANSWER REFUSE 7 - case unknown {HOST}")
    spec = tmp_path / "spec.md"
    spec.write_text(GOOD_SPEC_TEXT, encoding="utf-8")
    assert cli(cfg, personas, capsys, "intake", str(spec), "--id", "7", "--front-end") == (
        f"case unknown {HOST}\nWB: INTAKE REFUSE 7 - 1 problems")
    assert full(cfg) == before


@pytest.mark.parametrize("kind", ["unpriced", "round", "high"])
def test_intake_with_no_early_check_is_refused(kind, tmp_path, monkeypatch):
    cfg, personas = owner_wait(kind, tmp_path, monkeypatch)
    monkeypatch.setattr(mcp, "_owner_wait", lambda *a: None)
    before = full(cfg)
    assert tool(cfg, personas, "wb_intake", id="7", spec=GOOD_SPEC_TEXT + "\nMore.\n") == (
        f"WB: INTAKE REFUSE 7 - 1 problems: {INTAKE_WHY[kind]}", True)
    assert full(cfg) == before


@pytest.mark.parametrize("kind", ["unpriced", "round", "high"])
def test_intake_on_a_stale_read_is_refused(kind, tmp_path, monkeypatch):
    cfg, personas = owner_wait(kind, tmp_path, monkeypatch)
    before = full(cfg)
    real = (state.item_dir(cfg, "7") / "state.json").read_bytes()
    st = state.load(cfg, "7")
    st["question"] = {"case": 2, "text": "which colour?"}
    state.save(cfg, st)
    check = mcp._owner_wait

    def early(*a):  # the early check sees case 2; the state changes before the CLI loads it
        check(*a)
        (state.item_dir(cfg, "7") / "state.json").write_bytes(real)

    monkeypatch.setattr(mcp, "_owner_wait", early)
    assert tool(cfg, personas, "wb_intake", id="7", spec=GOOD_SPEC_TEXT + "\nMore.\n") == (
        f"WB: INTAKE REFUSE 7 - 1 problems: {INTAKE_WHY[kind]}", True)
    assert full(cfg) == before


def test_intake_refuses_a_case_2_that_is_2_0_under_the_lock(item, monkeypatch):
    cfg, personas, r = item
    r.add("spec-checker", "SPEC-CHECK 7: QUESTIONS - 1 questions")
    assert machine.run_next(cfg, personas, "7")["question"]["case"] == 2
    path = state.item_dir(cfg, "7") / "state.json"
    seen = path.read_bytes()
    st = state.load(cfg, "7")
    st["question"]["case"] = 2.0  # equal to 2 in Python: cur != old is False
    state.save(cfg, st)
    now = path.read_bytes()
    after = full(cfg)
    path.write_bytes(seen)  # the early check and the first load see case 2
    lock = state.answer_lock

    def locked(c, item_id):
        path.write_bytes(now)
        return lock(c, item_id)

    monkeypatch.setattr(state, "answer_lock", locked)
    assert tool(cfg, personas, "wb_intake", id="7", spec=GOOD_SPEC_TEXT + "\nMore.\n") == (
        f"WB: INTAKE REFUSE 7 - 1 problems: case unknown {HOST}", True)
    assert full(cfg) == after


def test_the_host_terminal_answers_an_unpriced_wait(item, tmp_path, capsys):
    cfg, personas = unpriced(item)
    answer = tmp_path / "answer.md"
    answer.write_text("go on", encoding="utf-8")
    assert cli(cfg, personas, capsys, "answer", "7", "--file", str(answer)) == "WB: ANSWER OK 7"
    assert state.load(cfg, "7")["status"] == "running"


def test_the_host_terminal_amends_an_unpriced_wait(item, tmp_path, capsys):
    cfg, personas = unpriced(item)
    spec = tmp_path / "spec.md"
    spec.write_text(GOOD_SPEC_TEXT + "\nMore.\n", encoding="utf-8")
    assert cli(cfg, personas, capsys, "intake", str(spec), "--id", "7") == (
        "NOTE: no ruling check is configured\nWB: INTAKE OK 7")
    assert state.load(cfg, "7")["stage"] == "spec-check"


def test_the_cli_help_names_the_front_end_flag(capsys):
    for command in ("answer", "intake"):
        with pytest.raises(SystemExit):
            main([command, "--help"])
        assert "refuse a wait that the owner clears at the host terminal" in " ".join(capsys.readouterr().out.split())


def test_a_front_end_intake_gives_only_the_wait_problem(item, tmp_path):
    from wb import intake
    cfg, personas = unpriced(item)
    spec = tmp_path / "spec.md"
    spec.write_text(GOOD_SPEC_TEXT + "\nTBD\n", encoding="utf-8")  # a spec problem too
    assert intake.intake(cfg, str(spec), "7", personas=personas, front_end=True) == [f"case 1 (the budget stop) {HOST}"]


def test_intake_with_no_flag_amends_an_unpriced_wait(item, tmp_path):
    from wb import intake
    cfg, personas = unpriced(item)
    spec = tmp_path / "spec.md"
    spec.write_text(GOOD_SPEC_TEXT + "\nMore.\n", encoding="utf-8")
    assert intake.intake(cfg, str(spec), "7", personas=personas) == []


def test_answer_with_no_flag_answers_an_unpriced_wait(item, tmp_path):
    cfg, _ = unpriced(item)
    answer = tmp_path / "answer.md"
    answer.write_text("go on", encoding="utf-8")
    assert machine.answer(cfg, "7", str(answer)) is None and state.load(cfg, "7")["status"] == "running"


def test_a_front_end_intake_refuses_a_question_that_is_not_an_object(item, tmp_path):
    from wb import intake
    cfg, personas, _ = item
    st = state.load(cfg, "7")
    st.update(status="waiting", question="x")
    state.save(cfg, st)
    spec = tmp_path / "spec.md"
    spec.write_text(GOOD_SPEC_TEXT, encoding="utf-8")
    assert intake.intake(cfg, str(spec), "7", personas=personas, front_end=True) == [f"case unknown {HOST}"]


# wb_wait MCP tool


def _fake_wait_clock(monkeypatch, actions=None):
    from wb import watch

    t, sleeps, acts = [0.0], [], actions or {}

    def sleep(s):
        assert len(sleeps) < 50000
        sleeps.append(s)
        t[0] += s
        for fn in acts.get(len(sleeps), []):
            fn()

    monkeypatch.setattr(watch, "clock", lambda: t[0])
    monkeypatch.setattr(watch, "sleep", sleep)
    return sleeps


def test_wb_wait_schema_in_tools_list():
    tools = {t["name"]: t for t in mcp.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/list"})["result"]["tools"]}
    schema = tools["wb_wait"]["inputSchema"]
    assert schema["required"] == ["ids"] and set(schema["properties"]) == {"ids", "seconds"}
    assert all(p["type"] == "string" for p in schema["properties"].values())


def test_wb_wait_change_and_timeout_are_not_errors(item, monkeypatch):
    from wb import events

    cfg, personas, _ = item
    log = state.home(cfg) / events.FILE

    def change_with_bad_event():
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "ab") as f:
            f.write(b"{bad json\n")
        st = state.load(cfg, "7")
        st["status"] = "waiting"
        state.save(cfg, st)

    _fake_wait_clock(monkeypatch, {1: [change_with_bad_event]})
    text, is_error = tool(cfg, personas, "wb_wait", ids="7 7", seconds="10")
    assert not is_error and text.startswith("WAIT: 7 stage=spec-check status=waiting ")
    assert text.endswith(" was=spec-check/running cause=state")
    _fake_wait_clock(monkeypatch)
    assert tool(cfg, personas, "wb_wait", ids="7 7", seconds="5") == ("WAIT: TIMEOUT 7 after 5 s", False)


@pytest.mark.parametrize("table,expected", [
    ({}, 540), ({"default_seconds": 900, "mcp_max_seconds": 300}, 300),
    ({"default_seconds": 120, "mcp_max_seconds": 300}, 120),
])
def test_wb_wait_default_seconds_uses_min_of_default_and_mcp_max(item, monkeypatch, table, expected):
    cfg, personas, _ = item
    if table:
        cfg["wait"] = table
    _fake_wait_clock(monkeypatch)
    assert tool(cfg, personas, "wb_wait", ids="7") == (f"WAIT: TIMEOUT 7 after {expected} s", False)


@pytest.mark.parametrize("bad,table,cap", [
    ("", {}, 540), ("0", {}, 540), ("-5", {}, 540), ("5.0", {}, 540),
    ("x", {}, 540), ("541", {}, 540), ("9" * 5000, {}, 540), ("11", {"mcp_max_seconds": 10}, 10),
])
def test_wb_wait_bad_seconds_is_error(item, monkeypatch, bad, table, cap):
    cfg, personas, _ = item
    if table:
        cfg["wait"] = table
    sleeps = _fake_wait_clock(monkeypatch)
    assert tool(cfg, personas, "wb_wait", ids="7", seconds=bad) == (
        f"wb_wait: seconds must be a whole number from 1 to {cap}", True) and sleeps == []


@pytest.mark.parametrize("empty", ["", "   ", "\t\n"])
def test_wb_wait_empty_ids_is_error(item, empty):
    cfg, personas, _ = item
    assert tool(cfg, personas, "wb_wait", ids=empty) == ("wb_wait: the argument ids holds no id", True)


@pytest.mark.parametrize("bad", ["../x", "-x", "a/b", "7 ../x", "7 -x"])
def test_wb_wait_bad_id_is_error(item, bad):
    cfg, personas, _ = item
    text, is_error = tool(cfg, personas, "wb_wait", ids=bad)
    assert is_error and text.startswith("wb: bad item id ")
    assert_one_line(text, cfg)


def test_wb_wait_bad_config_runs_before_seconds_check(item):
    cfg, personas, _ = item
    cfg["wait"] = {"mcp_max_seconds": 0}
    assert tool(cfg, personas, "wb_wait", ids="7", seconds="bad") == (
        "wb: wait.mcp_max_seconds must be a whole number from 1 to 3600", True)


def test_wb_wait_exit_2_gives_last_stderr_line_with_paths_redacted(item, monkeypatch):
    from wb import events

    cfg, personas, _ = item
    assert tool(cfg, personas, "wb_wait", ids="9") == ("wb: no state of item 9: <path>", True)
    log, path = state.home(cfg) / events.FILE, state.item_dir(cfg, "7") / "state.json"

    def bad_event_then_remove():
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "ab") as f:
            f.write(b"{bad json\n")
        path.unlink()

    _fake_wait_clock(monkeypatch, {1: [bad_event_then_remove]})
    assert tool(cfg, personas, "wb_wait", ids="7", seconds="10") == ("wb: no state of item 7: <path>", True)


@pytest.mark.parametrize("mode", ["missing", "corrupt"])
def test_wb_wait_exit_2_redacts_a_whole_state_path_with_a_space(tmp_path, monkeypatch, mode):
    from wb_fakes import make_cfg

    cfg, personas = make_cfg(tmp_path)
    cfg["state"]["home"] = str(tmp_path / "state dir" / "a b")
    st = state.new("7")
    st.update(stage="build", status="running")
    state.save(cfg, st)
    path = state.item_dir(cfg, "7") / "state.json"
    act = path.unlink if mode == "missing" else (lambda: path.write_text("{not json", encoding="utf-8"))
    _fake_wait_clock(monkeypatch, {1: [act]})
    text, is_error = tool(cfg, personas, "wb_wait", ids="7", seconds="10")
    want = ("wb: no state of item 7: <path>" if mode == "missing"
            else "wb: cannot read state of item 7 <path>: Expecting property name enclosed in double quotes:")
    assert is_error and text.startswith(want) and "dir" not in text and "b/7" not in text


def test_wb_wait_redaction_keeps_a_sibling_of_the_state_home_out_of_the_home_match(tmp_path):
    cfg = {"state": {"home": str(tmp_path / "state dir")}}
    text = f"wb: x {tmp_path}/state dir/7/state.json and {tmp_path}/state dirx/y"
    assert mcp._redact_state_home(text, cfg) == f"wb: x <path> and {tmp_path}/state dirx/y"
