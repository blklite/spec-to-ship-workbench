"""wb sets the ADO state of an item at each transition of the stage machine (wb/ado.py).

A fake ADO server (a local HTTP server in the test) stands in for dev.azure.com: ado._connect, the only
connection of wb/ado.py, is patched to reach it. The token is built at run time from pieces.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import ROOT
from wb import ado, cli, doctor, events, intake, machine, notify, state
from wb_fakes import HEAD, ONE_DOLLAR, SPEC, Replies, make_cfg, make_work_tree, reply

GO = "Notes.\n\nSPEC-CHECK 7: GO"
QUESTIONS = "Notes.\n\nSPEC-CHECK 7: QUESTIONS - 2 questions"
READY = "Built.\n\nBUILD: READY " + HEAD
CLOSE = "Review.\n\nREVIEW: CLOSE"
CR_CLEAN = "No findings.\n\nCODE-REVIEW: 0 findings (0 critical, 0 high, 0 medium, 0 low)"
SHA = "0123456789abcdef0123456789abcdef01234567"
DONE_SPEC = "# An item\n\n**Tier:** {tier}. **Size:** Small.\n**Live steps:** none\n## Story\n\nText.\n"


class FakeAdo:
    """The work items of 1 project: {id: {"state", "rev"}}; each request is logged as (method, path, headers, body).
    answer: {method: (code, body)} overrides; before_patch: runs before a PATCH (a hand change in between);
    echo: an error body holds the Authorization header; pause: seconds before each answer."""

    def __init__(self):
        self.items: dict[str, dict] = {}
        self.requests: list[tuple] = []
        self.answer: dict[str, tuple[int, bytes]] = {}
        self.before_patch = None
        self.echo = False
        self.pause = 0.0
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

            def _handle(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                fake.requests.append((method, self.path, dict(self.headers), body))
                if fake.pause:
                    time.sleep(fake.pause)
                if method in fake.answer:
                    code, data = fake.answer[method]
                    if fake.echo:
                        data += f" you sent {self.headers.get('Authorization')}".encode()
                    return self._send(code, data)
                m = re.fullmatch(r"/example/Example%20Project/_apis/wit/workitems/([0-9]+)\?api-version=7\.1",
                                 self.path)
                item = fake.items.get(m.group(1)) if m else None
                if item is None:
                    return self._send(404, b'{"message": "no such item"}')
                if method == "PATCH":
                    if fake.before_patch:
                        fake.before_patch(item)
                    if self.headers.get("Content-Type") != "application/json-patch+json":
                        return self._send(415, b"{}")
                    test, add = body
                    if test != {"op": "test", "path": "/rev", "value": item["rev"]}:
                        return self._send(412, b'{"message": "the rev changed"}')
                    assert add["op"] == "add"
                    if add["path"] == "/fields/System.State":
                        item.update(state=add["value"], rev=item["rev"] + 1)
                    elif add["path"] == "/fields/Microsoft.VSTS.Common.BusinessValue":
                        item.update(value=add["value"], rev=item["rev"] + 1)
                    else:
                        raise AssertionError(f"unexpected patch: {add!r}")
                fields = {"System.State": item["state"]}
                if "value" in item:
                    fields["Microsoft.VSTS.Common.BusinessValue"] = item["value"]
                reply = {"id": int(m.group(1)), "rev": item["rev"], "fields": fields}
                self._send(200, json.dumps(reply).encode())

            def do_GET(self):
                self._handle("GET")

            def do_PATCH(self):
                self._handle("PATCH")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def calls(self) -> list[tuple]:
        """(GET,), (PATCH, state) for System.State, or (PATCH, field, value) for another field."""
        out = []
        for m, _, _, b in self.requests:
            if m == "GET":
                out.append((m,))
            elif b[1]["path"] == "/fields/System.State":
                out.append((m, b[1]["value"]))
            else:
                out.append((m, b[1]["path"].removeprefix("/fields/"), b[1]["value"]))
        return out

    def patches(self) -> list:
        return [c[1] if len(c) == 2 else (c[1], c[2]) for c in self.calls() if c[0] == "PATCH"]


@pytest.fixture
def fake(monkeypatch):
    f = FakeAdo()
    monkeypatch.setattr(ado, "_connect", lambda timeout: http.client.HTTPConnection("127.0.0.1", f.port,
                                                                                    timeout=timeout))
    yield f
    f.server.shutdown()
    f.server.server_close()


def token_file(tmp_path: Path) -> tuple[str, Path]:
    token = "wbtest" + uuid.uuid4().hex  # built at run time: no file holds a real token
    path = tmp_path / "secrets" / "ado-token"
    path.parent.mkdir(exist_ok=True)
    path.write_text(token + "\n", encoding="utf-8")
    path.chmod(0o600)
    return token, path


def turn_on(cfg: dict, tmp_path: Path) -> str:
    token, path = token_file(tmp_path)
    cfg["ado"] = {"enabled": True, "org_url": "https://dev.azure.com/example/", "project": "Example Project",
                  "token_file": str(path), "timeout_seconds": 2}
    state.home(cfg).mkdir(parents=True, exist_ok=True)  # the events file
    return token


def evs(cfg: dict, *kinds) -> list[dict]:
    path = state.home(cfg) / events.FILE
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
    return [r for r in rows if r["kind"] in kinds]


def record_file(cfg, item_id="7") -> Path:
    return state.item_dir(cfg, item_id) / ado.FILE


def start(tmp_path, monkeypatch, on=True, item_id="7"):
    """An item after intake with [ado] on: (cfg, personas, replies)."""
    cfg, personas = make_cfg(tmp_path)
    if on:
        turn_on(cfg, tmp_path)
    make_work_tree(cfg, item_id)
    assert intake.intake(cfg, str(SPEC), item_id) == []
    return cfg, personas, Replies(monkeypatch, cfg)


def happy(r):
    for role, text in (("spec-checker", GO), ("builder", READY), ("reviewer", CLOSE), ("second-reviewer", CR_CLEAN)):
        if not r.queues[role]:
            r.add(role, text)
    return r


def delivered(tmp_path, tier, on=True, item_id="812", ado_state="In Review"):
    """An item at delivery with the ready record of wb, and its spec: the cfg."""
    cfg, _ = make_cfg(tmp_path)
    if on:
        turn_on(cfg, tmp_path)
    spec = tmp_path / f"spec-{item_id}.md"
    spec.write_text(DONE_SPEC.format(tier=tier), encoding="utf-8")
    st = state.new(item_id)
    st.update(stage="delivery", status="ready", tier=tier, spec={"path": str(spec), "sha256": "0" * 64})
    state.save(cfg, st)
    state.write_json(record_file(cfg, item_id), {"set": ado_state, "rev": 4})
    return cfg


def record_merge(cfg, item_id="812"):
    return cli.main(["record", item_id, "merge", "--sha", SHA, "--by", "main"], cfg=cfg, personas={"roles": {}})


# AC 1: the map


def test_each_transition_sends_its_state(tmp_path, monkeypatch, fake):
    fake.items["7"] = {"state": "New", "rev": 1}
    cfg, personas, r = start(tmp_path, monkeypatch)
    assert fake.calls() == [("GET",), ("PATCH", "Approved"),
                            ("GET",), ("PATCH", "Microsoft.VSTS.Common.BusinessValue", 5)]  # intake + value
    st = machine.run_next(cfg, personas, "7") if happy(r) else None
    assert (st["stage"], st["status"]) == ("delivery", "ready")
    assert fake.calls() == [("GET",), ("PATCH", "Approved"),
                            ("GET",), ("PATCH", "Microsoft.VSTS.Common.BusinessValue", 5),
                            ("GET",),  # the spec-check step: intake, Approved already
                            ("GET",), ("PATCH", "Executing"),  # the build step
                            ("GET",), ("GET",),  # the 2 review steps: build, Executing already
                            ("GET",), ("PATCH", "In Review")]  # ready
    assert fake.items["7"]["state"] == "In Review"
    assert json.loads(record_file(cfg).read_text()) == {"set": "In Review", "rev": 5}
    assert evs(cfg, "ado_failed", "ado_held") == []
    for _, path, headers, _ in fake.requests:
        assert path.startswith("/example/Example%20Project/_apis/wit/workitems/7?")
        assert headers["Authorization"].startswith("Basic ")


def test_a_wait_sends_the_waiting_state(tmp_path, monkeypatch, fake):
    fake.items["7"] = {"state": "New", "rev": 1}
    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("spec-checker", QUESTIONS)
    st = machine.run_next(cfg, personas, "7")
    assert st["status"] == "waiting"
    assert fake.patches() == ["Approved", ("Microsoft.VSTS.Common.BusinessValue", 5), cfg["owner"]["waiting_state"]]
    cfg["ado"]["states"] = {"wait": "Waiting for the owner by name"}  # [ado.states] wins over the default
    fake.items["7"]["state"] = "Approved"
    state.write_json(record_file(cfg), {"set": "Approved", "rev": 9})
    assert ado.sync(cfg, "7", "wait") == "Waiting for the owner by name"


def test_the_ready_of_an_answer_after_an_unpriced_last_step_sends_in_review(tmp_path, monkeypatch, fake):
    fake.items["7"] = {"state": "New", "rev": 1}
    cfg, personas, _ = start(tmp_path, monkeypatch)
    st = state.load(cfg, "7")
    st["stage"] = "delivery"  # the delivery branch of run-next: no step runs
    state.save(cfg, st)
    assert machine.run_next(cfg, personas, "7")["status"] == "ready"
    assert fake.calls() == [("GET",), ("PATCH", "Approved"),
                            ("GET",), ("PATCH", "Microsoft.VSTS.Common.BusinessValue", 5),
                            ("GET",), ("PATCH", "In Review")]


@pytest.mark.parametrize("tier, sent", [("Low", "Done"), ("Medium", "Done"), ("High", "In Review")])
def test_a_merge_record_sends_done_when_due_else_ready(tmp_path, fake, capsys, tier, sent):
    fake.items["812"] = {"state": "In Review", "rev": 4}
    cfg = delivered(tmp_path, tier)
    assert record_merge(cfg) == 0
    assert capsys.readouterr().out.splitlines()[-1] == f"ADO: {sent}"
    assert fake.items["812"]["state"] == sent
    assert fake.patches() == ([sent] if sent == "Done" else [])
    assert json.loads(record_file(cfg, "812").read_text())["set"] == sent


def test_wb_deliver_and_wb_gate_send_nothing(tmp_path, monkeypatch, fake):
    from test_wb_deliver import Item
    from test_wb_gate import Gate
    from wb import deliver

    fake.items["7"] = {"state": "In Review", "rev": 1}
    for name in ("deliver", "gate"):
        (tmp_path / name).mkdir()
    item = Item(tmp_path / "deliver", monkeypatch)
    turn_on(item.cfg, tmp_path)
    assert re.fullmatch("MERGED [0-9a-f]{40}", deliver.deliver(item.cfg, "7"))
    assert state.load(item.cfg, "7")["records"]["merge"]
    assert deliver.wait(item.cfg, "7", "a deliver wait") == "WAIT a deliver wait"  # machine.tell at delivery
    assert state.load(item.cfg, "7")["status"] == "waiting"
    g = Gate(tmp_path / "gate", monkeypatch)
    turn_on(g.cfg, tmp_path)
    g.run()
    assert g.gates()
    assert fake.requests == [] and not record_file(item.cfg).exists() and not record_file(g.cfg).exists()


def test_a_part_id_gives_no_call_and_no_event(tmp_path, fake):
    cfg, _ = make_cfg(tmp_path)
    cfg["ado"] = {"enabled": "not even checked"}
    for item_id in ("767l", "7-a", ""):
        assert ado.sync(cfg, item_id, "ready") == ""
    assert fake.requests == [] and evs(cfg, "ado_failed", "ado_held") == []


# AC 2: the hand rule


@pytest.mark.parametrize("current, record, transition", [
    ("Done", {"set": "Done", "rev": 3}, "ready"),  # wb set Done: a closed state is never moved back
    ("Closed", None, "intake"),
    ("Removed", {"set": "Removed", "rev": 3}, "build"),
    ("Draft", {"set": "Executing", "rev": 3}, "ready"),  # a hand change, to a start state too
    ("Executing", None, "intake"),  # no record and not a start state
])
def test_a_hand_state_is_held(tmp_path, fake, current, record, transition):
    cfg, _ = make_cfg(tmp_path)
    turn_on(cfg, tmp_path)
    fake.items["7"] = {"state": current, "rev": 3}
    if record:
        state.write_json(record_file(cfg), record)
    before = record_file(cfg).read_bytes() if record else None
    assert ado.sync(cfg, "7", transition) == f"held ({current})"
    assert fake.calls() == [("GET",)]
    held = evs(cfg, "ado_held")
    assert len(held) == 1 and evs(cfg, "ado_failed") == []
    assert {k: held[0][k] for k in ("transition", "state", "ado_state")} == {
        "transition": transition, "state": ado.settings(cfg)["states"][transition], "ado_state": current}
    assert held[0]["reason"]
    if record:
        assert record_file(cfg).read_bytes() == before
    else:
        assert not record_file(cfg).exists()


@pytest.mark.parametrize("current", ["New", "Draft", "Approved"])
def test_a_start_state_with_no_record_is_set(tmp_path, fake, current):
    cfg, _ = make_cfg(tmp_path)
    turn_on(cfg, tmp_path)
    fake.items["7"] = {"state": current, "rev": 3}
    assert ado.sync(cfg, "7", "build") == "Executing"
    assert fake.patches() == ["Executing"]
    assert json.loads(record_file(cfg).read_text()) == {"set": "Executing", "rev": 4}


def test_the_wanted_state_only_saves_the_record(tmp_path, fake):
    cfg, _ = make_cfg(tmp_path)
    turn_on(cfg, tmp_path)
    fake.items["7"] = {"state": "Done", "rev": 8}  # the owner set Done by hand before a Done-due merge
    state.write_json(record_file(cfg), {"set": "In Review", "rev": 5})
    assert ado.sync(cfg, "7", "done") == "Done"
    assert fake.calls() == [("GET",)]
    assert json.loads(record_file(cfg).read_text()) == {"set": "Done", "rev": 8}
    assert evs(cfg, "ado_failed", "ado_held") == []


def test_a_rev_change_between_get_and_patch_is_http_412(tmp_path, fake):
    cfg, _ = make_cfg(tmp_path)
    turn_on(cfg, tmp_path)
    fake.items["7"] = {"state": "Approved", "rev": 3}
    state.write_json(record_file(cfg), {"set": "Approved", "rev": 3})
    fake.before_patch = lambda item: item.update(state="Draft", rev=item["rev"] + 1)  # a hand change in between
    assert ado.sync(cfg, "7", "build") == "failed (HTTP 412)"
    assert fake.items["7"]["state"] == "Draft"
    assert [e["reason"] for e in evs(cfg, "ado_failed")] == ["HTTP 412"]
    assert json.loads(record_file(cfg).read_text()) == {"set": "Approved", "rev": 3}


# AC 3: the endings


def _refused(monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # closed again: nothing listens
    monkeypatch.setattr(ado, "_connect", lambda timeout: http.client.HTTPConnection("127.0.0.1", port,
                                                                                    timeout=timeout))


ENDINGS = {
    "config: enabled": lambda c, f, t, m: c["ado"].update(enabled="yes"),
    "config: org_url": lambda c, f, t, m: c["ado"].update(org_url="https://dev.azure.com.example.invalid/x/"),
    "config: project": lambda c, f, t, m: c["ado"].update(project=""),
    "config: token_file": lambda c, f, t, m: c["ado"].update(token_file="ado-token"),
    "config: timeout_seconds": lambda c, f, t, m: c["ado"].update(timeout_seconds="10"),
    "config: start_states": lambda c, f, t, m: c["ado"].update(start_states="New"),
    "config: states.ready": lambda c, f, t, m: c["ado"].update(states={"ready": 3}),
    "token file: missing": lambda c, f, t, m: Path(c["ado"]["token_file"]).unlink(),
    "token file: mode is not 0600": lambda c, f, t, m: Path(c["ado"]["token_file"]).chmod(0o640),
    "token file: not a regular file": lambda c, f, t, m: c["ado"].update(token_file=str(t)),
    "token file: too long": lambda c, f, t, m: Path(c["ado"]["token_file"]).write_text("x" * 4097),
    "network: TimeoutError": lambda c, f, t, m: (setattr(f, "pause", 1.0), c["ado"].update(timeout_seconds=0.2)),
    "network: ConnectionRefusedError": lambda c, f, t, m: _refused(m),
    "HTTP 404": lambda c, f, t, m: f.items.pop("7"),
    "HTTP 409": lambda c, f, t, m: f.answer.update(PATCH=(409, b"{}")),
    "HTTP 412": lambda c, f, t, m: f.answer.update(PATCH=(412, b"{}")),
    "HTTP 500": lambda c, f, t, m: f.answer.update(GET=(500, b"{}")),
    "HTTP 302": lambda c, f, t, m: f.answer.update(GET=(302, b"")),  # a redirect is never followed
    "bad response": lambda c, f, t, m: f.answer.update(GET=(200, b"not json")),
    "ado.json: not JSON": lambda c, f, t, m: (record_file(c).parent.mkdir(parents=True, exist_ok=True),
                                              record_file(c).write_text("{")),
    "ado.json: Is a directory": lambda c, f, t, m: record_file(c).mkdir(parents=True),
    "ado.json: no set": lambda c, f, t, m: state.write_json(record_file(c), {"rev": 1}),
    "ado.json: no rev": lambda c, f, t, m: state.write_json(record_file(c), {"set": "New"}),  # a corrupt record
    "ado.json: bad rev": lambda c, f, t, m: state.write_json(record_file(c), {"set": "New", "rev": True}),
}


@pytest.mark.parametrize("reason", list(ENDINGS))
def test_each_ending_gives_its_reason_and_1_ado_failed(tmp_path, monkeypatch, fake, reason):
    cfg, _ = make_cfg(tmp_path)
    turn_on(cfg, tmp_path)
    fake.items["7"] = {"state": "New", "rev": 1}
    ENDINGS[reason](cfg, fake, tmp_path, monkeypatch)
    assert ado.sync(cfg, "7", "intake") == f"failed ({reason})"
    failed = evs(cfg, "ado_failed")
    assert [(e["transition"], e["reason"]) for e in failed] == [("intake", reason)]
    if reason.startswith(("config", "token file", "ado.json")):
        assert fake.requests == []  # no call, and so no PATCH
    if reason.startswith("ado.json"):
        assert record_file(cfg).exists()  # left as it was


def test_a_bad_reply_field_is_a_bad_response(tmp_path, fake):
    cfg, _ = make_cfg(tmp_path)
    turn_on(cfg, tmp_path)
    for body in (b'{"rev": 1, "fields": {}}', b'{"rev": "1", "fields": {"System.State": "New"}}', b"[]"):
        fake.answer["GET"] = (200, body)
        assert ado.sync(cfg, "7", "intake") == "failed (bad response)"


def test_a_fault_never_leaves_sync(tmp_path, monkeypatch, fake):
    cfg, _ = make_cfg(tmp_path)
    turn_on(cfg, tmp_path)
    monkeypatch.setattr(ado, "_record", lambda path: 1 / 0)
    assert ado.sync(cfg, "7", "intake") == "failed (error: ZeroDivisionError)"


def _snapshot(cfg, item_id):
    st = state.load(cfg, item_id)
    return {k: st[k] for k in ("stage", "status", "rounds_used", "question")}, [s["role"] for s in st["steps"]]


def _run_all(tmp_path, monkeypatch, capsys, on):
    """intake, run-next and wb record merge on the CLI: their outputs and exit codes, and the item."""
    tmp_path.mkdir()
    cfg, personas = make_cfg(tmp_path)
    if on:
        turn_on(cfg, tmp_path)
    make_work_tree(cfg, "7")
    out = []
    out.append((cli.main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas),
                capsys.readouterr().out))
    happy(Replies(monkeypatch, cfg))
    st = machine.run_next(cfg, personas, "7")
    out.append(cli.result_line(st))
    out.append((cli.main(["record", "7", "merge", "--sha", SHA, "--by", "main"], cfg=cfg, personas=personas),
                capsys.readouterr().out))
    return cfg, out, _snapshot(cfg, "7")


def test_a_failing_server_ends_each_command_as_when_off(tmp_path, monkeypatch, fake, capsys):
    _, off_out, off_state = _run_all(tmp_path / "off", monkeypatch, capsys, on=False)
    fake.answer.update(GET=(500, b"{}"), PATCH=(500, b"{}"))
    cfg, on_out, on_state = _run_all(tmp_path / "on", monkeypatch, capsys, on=True)
    assert on_state == off_state and on_state[0]["status"] == "ready"
    assert on_out[:2] == off_out[:2]
    assert on_out[2] == (off_out[2][0], off_out[2][1] + "ADO: failed (HTTP 500)\n")
    assert len(evs(cfg, "ado_failed")) == 8  # 1 each: intake, value, 4 step starts, ready, merge
    assert not record_file(cfg).exists()


# rework round 2 (the ruling on the Medium of step 7): an ado token FAIL of the doctor never stops intake

def _doctor_host(tmp_path, monkeypatch):
    """[ado] on and the real doctor: each other check passes (a push token file of mode 0600; the repository check,
    which runs git ls-remote, gives no FAIL: no network)."""
    cfg, personas = make_cfg(tmp_path)
    turn_on(cfg, tmp_path)
    push = tmp_path / "secrets" / "push-token"
    push.write_text("wbtest" + uuid.uuid4().hex + "\n", encoding="utf-8")
    push.chmod(0o600)
    cfg["delivery"]["push_token_file"] = str(push)
    monkeypatch.setattr(doctor, "_repository", lambda cfg, repo=None, url=None: [])
    make_work_tree(cfg, "7")
    return cfg, personas


INTAKE_ADO_FAILS = {  # the case: (its change of [ado], the reason of the ado_failed of intake)
    "missing": (lambda c: Path(c["ado"]["token_file"]).unlink(), "token file: missing"),
    "group_readable": (lambda c: Path(c["ado"]["token_file"]).chmod(0o640), "token file: mode is not 0600"),
    "bad_org_url": (lambda c: c["ado"].update(org_url="http://dev.azure.com/example/"), "config: org_url"),
}


@pytest.mark.real_doctor
@pytest.mark.parametrize("case", list(INTAKE_ADO_FAILS))
def test_an_ado_token_fail_never_stops_intake(tmp_path, monkeypatch, fake, capsys, case):
    cfg, personas = _doctor_host(tmp_path, monkeypatch)
    change, reason = INTAKE_ADO_FAILS[case]
    change(cfg)
    assert [n for n, reasons in doctor.checks(cfg, personas) if reasons] == ["ado token"]  # the doctor FAILs
    assert cli.main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "WB: INTAKE OK 7"
    assert [(e["transition"], e["reason"]) for e in evs(cfg, "ado_failed")] == [("intake", reason), ("value", reason)]
    assert fake.requests == []  # no HTTP call
    assert state.load(cfg, "7")["stage"] == "spec-check"


@pytest.mark.real_doctor
def test_wb_doctor_still_fails_on_the_ado_token(tmp_path, monkeypatch, capsys):
    cfg, personas = _doctor_host(tmp_path, monkeypatch)
    path = Path(cfg["ado"]["token_file"])
    path.unlink()
    assert cli.main(["doctor"], cfg=cfg, personas=personas) == 1
    assert capsys.readouterr().out.splitlines()[-2:] == [
        f"DOCTOR: FAIL ado token: cannot stat the ADO token file {path}: No such file or directory", "DOCTOR: FAIL 1"]


@pytest.mark.real_doctor
def test_each_other_doctor_fail_still_stops_intake_with_ado_on(tmp_path, monkeypatch, fake, capsys):
    cfg, personas = _doctor_host(tmp_path, monkeypatch)
    Path(cfg["ado"]["token_file"]).unlink()
    Path(cfg["delivery"]["push_token_file"]).chmod(0o640)
    assert cli.main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas) == 1
    out = capsys.readouterr().out
    assert "doctor: push token: " in out and "ado token" not in out
    assert out.splitlines()[-1].startswith("WB: INTAKE REFUSE 7 - ")
    assert not state.exists(cfg, "7") and fake.requests == [] and evs(cfg, "ado_failed") == []


# AC 4: no token leak


def test_clean_hides_the_token_and_its_base64_form_and_cuts_at_200():
    token = "wbtest" + uuid.uuid4().hex
    basic = base64.b64encode(f":{token}".encode()).decode()
    assert ado.clean(f"a {token} b Basic {basic} c", token) == "a *** b Basic *** c"
    assert ado.clean("x" * 300, token) == "x" * 200
    assert ado.clean("plain", None) == "plain"


def test_the_token_never_leaks(tmp_path, monkeypatch, fake, capsys):
    fake.items["7"] = {"state": "New", "rev": 1}
    cfg, personas = make_cfg(tmp_path)
    token = turn_on(cfg, tmp_path)
    basic = base64.b64encode(f":{token}".encode()).decode()
    make_work_tree(cfg, "7")
    assert cli.main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas) == 0
    fake.items["7"]["state"] = "Draft"  # a hand change; its reason holds the token, as a fault could make it
    monkeypatch.setattr(ado, "_held", lambda current, record, starts: f"echo {token} Basic {basic}")
    assert ado.sync(cfg, "7", "build") == "held (Draft)"
    assert evs(cfg, "ado_held")[0]["reason"] == "echo *** Basic ***"
    monkeypatch.undo()
    monkeypatch.setattr(ado, "_connect", lambda timeout: http.client.HTTPConnection("127.0.0.1", fake.port,
                                                                                    timeout=timeout))
    state.write_json(record_file(cfg), {"set": "Draft", "rev": 1})
    fake.echo = True  # each error body echoes the Authorization header
    fake.answer["PATCH"] = (500, b'{"message": "failed"}')
    happy(Replies(monkeypatch, cfg))
    assert machine.run_next(cfg, personas, "7")["status"] == "ready"
    assert cli.main(["record", "7", "merge", "--sha", SHA, "--by", "main"], cfg=cfg, personas=personas) == 0
    assert all(h["Authorization"] == f"Basic {basic}" for _, _, h, _ in fake.requests)  # sent in the header only
    assert len(evs(cfg, "ado_failed")) >= 3
    out = capsys.readouterr()
    secret_file = Path(cfg["ado"]["token_file"])
    for text in (out.out, out.err, json.dumps(dict(os.environ)),
                 *(p.read_text(errors="replace") for p in tmp_path.rglob("*") if p.is_file() and p != secret_file)):
        assert token not in text and basic not in text
    for _, path, _, body in fake.requests:
        assert token not in path + json.dumps(body) and basic not in path + json.dumps(body)


def test_a_token_in_the_ado_state_of_the_server_never_goes_into_an_event(tmp_path, fake):
    cfg, _ = make_cfg(tmp_path)
    token = turn_on(cfg, tmp_path)
    basic = base64.b64encode(f":{token}".encode()).decode()
    echoed = f"Draft {token} Basic {basic}"  # a server that echoes the header in System.State
    fake.answer["GET"] = (200, json.dumps({"rev": 1, "fields": {"System.State": echoed}}).encode())
    assert ado.sync(cfg, "7", "build") == "held (Draft *** Basic ***)"  # no record and not a start state
    fake.answer["GET"] = (200, json.dumps({"rev": "1", "fields": {"System.State": echoed}}).encode())
    assert ado.sync(cfg, "7", "build") == "failed (bad response)"
    rows = evs(cfg, "ado_held", "ado_failed")
    assert [(e["kind"], e["ado_state"]) for e in rows] == [("ado_held", "Draft *** Basic ***"),
                                                         ("ado_failed", "Draft *** Basic ***")]
    text = (state.home(cfg) / events.FILE).read_text(encoding="utf-8")
    assert token not in text and basic not in text


# AC 5: off by default


@pytest.mark.parametrize("table", [None, {"enabled": False}, {"enabled": False, "org_url": "x"}, {}])
def test_off_makes_no_call_no_file_and_no_event(tmp_path, monkeypatch, fake, capsys, table):
    fake.answer.update(GET=(500, b"{}"), PATCH=(500, b"{}"))
    cfg, personas = make_cfg(tmp_path)
    assert "ado" not in cfg  # the example config: no [ado]
    if table is not None:
        cfg["ado"] = table
    make_work_tree(cfg, "7")
    assert cli.main(["intake", str(SPEC), "--id", "7"], cfg=cfg, personas=personas) == 0
    happy(Replies(monkeypatch, cfg))
    assert machine.run_next(cfg, personas, "7")["status"] == "ready"
    assert cli.main(["record", "7", "merge", "--sha", SHA, "--by", "main"], cfg=cfg, personas=personas) == 0
    assert "ADO:" not in capsys.readouterr().out
    assert fake.requests == [] and not record_file(cfg).exists() and evs(cfg, "ado_failed", "ado_held") == []
    assert ado.sync(cfg, "7", "ready") == "" and not ado.enabled(cfg)


# AC 6: the docs


def test_notify_skips_ado_held_and_gives_ado_failed_as_fyi():
    assert "ado_held" in notify.QUIET_KINDS and "ado_failed" not in notify.QUIET_KINDS
    assert "ado_failed" in events.__doc__ and "ado_held" in events.__doc__


def _sections(text: str) -> dict[str, str]:
    parts = re.split(r"\n## (.+)\n", text)
    return dict(zip(parts[1::2], parts[2::2]))


def test_the_readme_the_docstrings_and_the_example_config_state_the_ado_sync():
    text = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    sections = _sections(text)
    sync = sections["ADO sync"]
    for pin in ("`intake`", "`build`", "`ready`", "`wait`", "`done`", "`Executing`", "`ado.json`", "`start_states`",
                "Done, Closed or Removed", "`test` of `/rev`", "`ado_failed`", "`ado_held`", "`config: <key>`",
                "`token file: <why>`", "`network: <class>`", "`HTTP <code>`", "`bad response`", "`ado.json: <why>`",
                "`***`", "Authorization", "`ADO: <state>`", "`ADO: held (<C>)`", "`ADO: failed (<reason>)`"):
        assert pin in sync, pin
    assert "`ado.json`" in sections["The item folder"]
    rows = {line.split("|")[1].strip(): line for line in text.splitlines() if line.startswith("| `")}
    assert "**ado token**" in rows["`doctor`"]
    assert "`ado_failed`" in rows["`notify`"] and "`ado_held`" in rows["`notify`"]
    assert "ado token" in doctor.__doc__ and "6th" in doctor.__doc__
    example = (ROOT / "config" / "workbench.example.toml").read_text(encoding="utf-8")
    table = example[example.index("# [ado]"):]
    for key in ("enabled", "org_url", "project", "token_file", "timeout_seconds", "start_states", "[ado.states]"):
        assert f"# {key}" in table or f"# {key} =" in table or key in table, key
    assert "# org_url = \"https://dev.azure.com/example/\"" in table
    assert "\n[ado]" not in example  # commented: off by default


# an unpriced final review waits, and ready comes only after the answer


def watch_publish(monkeypatch) -> list:
    """Each ready or wait of events.append and ado.sync, with the status of the saved state at that call."""
    real_append, real_sync, seen = events.append, ado.sync, []

    def append(cfg, kind, item_id, **data):
        if kind in ("ready", "wait"):
            seen.append(("event", kind, state.load(cfg, item_id)["status"]))
        return real_append(cfg, kind, item_id, **data)

    def sync(cfg, item_id, transition):
        if transition in ("ready", "wait"):
            seen.append(("ado", transition, state.load(cfg, item_id)["status"]))
        return real_sync(cfg, item_id, transition)
    monkeypatch.setattr(events, "append", append)
    monkeypatch.setattr(ado, "sync", sync)
    return seen


def test_an_unpriced_final_review_sends_wait_not_ready(tmp_path, monkeypatch, fake):
    fake.items["7"] = {"state": "New", "rev": 1}
    cfg, personas, r = start(tmp_path, monkeypatch)
    r.add("reviewer", reply(CLOSE, ONE_DOLLAR, model="fake-model"))  # the reviewer runs last
    seen = watch_publish(monkeypatch)
    st = machine.run_next(cfg, personas, "7") if happy(r) else None
    assert (st["stage"], st["status"], st["question"]["case"]) == ("delivery", "waiting", 1)
    assert seen == [("event", "wait", "waiting"), ("ado", "wait", "waiting")]  # AC 1: no ready
    assert fake.patches()[-1] == cfg["owner"]["waiting_state"]
    (tmp_path / "answer.md").write_text("go on", encoding="utf-8")
    assert machine.answer(cfg, "7", str(tmp_path / "answer.md")) is None
    assert machine.run_next(cfg, personas, "7")["status"] == "ready"
    assert seen[2:] == [("event", "ready", "ready"), ("ado", "ready", "ready")]  # AC 2: 1 of each, after the save
    assert fake.items["7"]["state"] == "In Review"
