import base64
import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import ROOT
from test_wb_value import SHA, _ado_on
from wb import ado, cli, run, state
from wb_fakes import make_cfg

HEADER = "wb_id\tado\trepo\ttitle\ttier\tmerged\tpoints\tcategory\treason\testimated\n"
COMMAND = "python -m wb value-import <tsv> [--dry-run]"


def row(item="t1", number="9001", points="5", reason="-  saves time"):
    return [item, number, "", "", "", "", points, "time", reason, "estimated"]


@pytest.fixture
def batch(tmp_path, capsys):
    cfg, personas = make_cfg(tmp_path)
    token = _ado_on(cfg, tmp_path)
    path = tmp_path / "batch.tsv"

    def invoke(*args):
        try:
            code = cli.main(["value-import", str(path), *args], cfg=cfg, personas=personas)
        except SystemExit as exc:
            code = exc.code
        out, err = capsys.readouterr()
        return code, out.splitlines(), err

    def seed(item="t1", *, merged=True, value=None):
        st = state.new(item)
        if merged:
            st["records"]["merge"] = {"done": "due", "sha": SHA}
        if value is not None:
            st["value"] = value
        state.save(cfg, st)
        return state.item_dir(cfg, item) / "state.json"

    def write(*rows):
        path.write_text(HEADER + "".join("\t".join(fields) + "\n" for fields in rows), encoding="utf-8")

    return cfg, personas, token, path, invoke, seed, write


@pytest.fixture
def server(monkeypatch):
    items, errors, requests = {}, {}, []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_item(self):
            number = self.path.split("?")[0].rsplit("/", 1)[-1]
            size = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(size)) if size else None
            requests.append((self.command, number, self.path, dict(self.headers), body))
            code, reply = errors.get((self.command, number), (200, items.get(number, {"rev": 1, "fields": {}})))
            if code is None:
                return
            if code == 200 and self.command == "PATCH":
                assert self.headers["Content-Type"] == "application/json-patch+json"
                assert body[0] == {"op": "test", "path": "/rev", "value": reply["rev"]}
                for change in body[1:]:
                    assert change["op"] == "add"
                    reply["fields"][change["path"].removeprefix("/fields/")] = change["value"]
                reply["rev"] += 1
                items[number] = reply
            self.send_response(code)
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

        do_GET = do_PATCH = handle_item

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        worker = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        monkeypatch.setattr(ado, "_connect", lambda timeout: http.client.HTTPConnection(
            "127.0.0.1", httpd.server_port, timeout=timeout))
        try:
            yield items, errors, requests
        finally:
            httpd.shutdown()
            worker.join()


def test_command_is_in_docstring_and_readme():
    readme = (ROOT / "wb/README.md").read_text(encoding="utf-8")
    commands = readme.split("\n## Commands\n")[1].split("\n## ")[0]
    assert COMMAND in cli.__doc__
    for phrase in (COMMAND, "highest", "WB:", "ADO:", "IMPORT:"):
        assert phrase in commands


@pytest.mark.parametrize("content, message", [
    ("", "bad header"),
    (HEADER.replace("title", "Title") + "\t".join(row()), "bad header"),
    (HEADER, "no row"),
    (HEADER + "\t".join(row()) + "\n\n", "bad row 3 (fields)"),
])
def test_header_and_empty_rows(batch, server, content, message):
    _, _, _, path, invoke, seed, _ = batch
    saved = seed()
    before = saved.read_bytes()
    path.write_text(content, encoding="utf-8")
    assert invoke() == (2, [], f"IMPORT: {message}\n")
    assert not server[2] and saved.read_bytes() == before


@pytest.mark.parametrize("index, value, column", [
    (None, None, "fields"), (0, "../t2", "wb_id"), (0, "t1", "wb_id"),
    (1, "09002", "ado"), (1, "0", "ado"), (1, "9002x", "ado"),
    (6, "0", "points"), (6, "11", "points"), (6, "01", "points"), (6, " 5", "points"),
    (7, "extra", "category"), (8, "   ", "reason"), (8, "x" * 201, "reason"),
    (9, "Estimated", "estimated"),
])
def test_bad_row(batch, server, index, value, column):
    _, _, _, _, invoke, seed, write = batch
    saved = seed()
    before = saved.read_bytes()
    bad = row("t2", "9002")
    if index is None:
        bad.pop()
    else:
        bad[index] = value
    write(row(), bad)
    assert invoke() == (2, [], f"IMPORT: bad row 3 ({column})\n")
    assert not server[2] and saved.read_bytes() == before


@pytest.mark.parametrize("problem", ["missing", "directory", "encoding"])
def test_cannot_read(batch, server, problem):
    _, _, _, path, invoke, seed, _ = batch
    saved = seed()
    before = saved.read_bytes()
    if problem == "directory":
        path.mkdir()
    elif problem == "encoding":
        path.write_bytes(b"\xff")
    assert invoke() == (2, [], f"IMPORT: cannot read {path}\n")
    assert not server[2] and saved.read_bytes() == before


@pytest.mark.parametrize("setting, value, reason", [
    ("enabled", False, "off"), ("org_url", "invalid", "config: org_url"),
    ("mode", 0o644, "token file: mode is not 0600"),
])
def test_bad_ado_config(batch, server, setting, value, reason):
    cfg, _, _, _, invoke, seed, write = batch
    saved = seed()
    before = saved.read_bytes()
    write(row())
    if setting == "mode":
        Path(cfg["ado"]["token_file"]).chmod(value)
    else:
        cfg["ado"][setting] = value
    assert invoke() == (2, [], f"IMPORT: ado {reason}\n")
    assert not server[2] and saved.read_bytes() == before


def test_wb_rows_and_counts(batch, server, capsys, monkeypatch):
    cfg, personas, _, path, invoke, seed, write = batch
    seed()
    seed("t2", value={"estimated": True, "points": 1})
    seed("t3", value={"estimated": False})
    seed("t4", merged=False)
    seed("t6")
    monkeypatch.setattr(run, "holder", lambda path: 123 if path.parent.name == "t6" else None)
    write(row(), *(row(f"t{i}") for i in range(2, 7)))
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    code, lines, err = invoke()
    assert code == 1 and err == ""
    assert lines == [
        "WB: t1 written", "WB: t2 skipped (has a Value)", "WB: t3 skipped (has a Value)",
        "WB: t4 failed (item t4 has no merge record)",
        f"WB: t5 failed (no state of item t5: {state.item_dir(cfg, 't5') / 'state.json'})",
        "WB: t6 failed (a run is going (pid 123))",
        "ADO: 9001 written 5",
        "IMPORT: wb written 1, skipped 2, failed 3; ADO written 1, skipped 0, failed 0",
    ]
    assert state.load(cfg, "t1")["value"]["reason"] == "- saves time"
    assert state.load(cfg, "t2")["value"]["points"] == 1
    assert cli.main(["status", "t1"], cfg=cfg, personas=personas) == 0
    assert "(estimated)" in capsys.readouterr().out


@pytest.mark.parametrize("tags, expected", [("", "value-estimated"), ("a; b", "a; b; value-estimated"),
                                            ("a; value-estimated", "a; value-estimated")])
def test_ado_highest_numeric_order_existing_and_second_run(batch, server, tags, expected):
    cfg, _, _, _, invoke, seed, write = batch
    items, _, requests = server
    items["9002"] = {"rev": 7, "fields": {"System.Tags": tags}}
    items["10000"] = {"rev": 2, "fields": {ado.BUSINESS_VALUE_FIELD: 0}}
    saved = [seed(item) for item in ("t1", "t2a", "t2b")]
    write(row(number="10000", points="1"), row("t2a", "9002", "3"),
          row("t2b", "9002", "10", "x" * 200))
    assert invoke() == (0, [
        "WB: t1 written", "WB: t2a written", "WB: t2b written",
        "ADO: 9002 written 10", "ADO: 10000 skipped (has a Business Value)",
        "IMPORT: wb written 3, skipped 0, failed 0; ADO written 1, skipped 1, failed 0",
    ], "")
    assert [(m, n) for m, n, *_ in requests] == [("GET", "9002"), ("PATCH", "9002"), ("GET", "10000")]
    assert items["9002"]["fields"] == {ado.BUSINESS_VALUE_FIELD: 10, "System.Tags": expected}
    assert items["10000"]["fields"] == {ado.BUSINESS_VALUE_FIELD: 0}
    assert not list(state.home(cfg).rglob("ado.json"))
    before = [path.read_bytes() for path in saved]
    requests.clear()
    assert invoke() == (0, [
        "WB: t1 skipped (has a Value)", "WB: t2a skipped (has a Value)", "WB: t2b skipped (has a Value)",
        "ADO: 9002 skipped (has a Business Value)", "ADO: 10000 skipped (has a Business Value)",
        "IMPORT: wb written 0, skipped 3, failed 0; ADO written 0, skipped 2, failed 0",
    ], "")
    assert [(m, n) for m, n, *_ in requests] == [("GET", "9002"), ("GET", "10000")]
    assert [path.read_bytes() for path in saved] == before


def test_dry_run(batch, server, monkeypatch):
    _, _, _, _, invoke, seed, write = batch
    saved = [seed(), seed("t2", value={}), seed("t3", merged=False)]
    before = [p.read_bytes() for p in saved]
    server[0]["9002"] = {"rev": 1, "fields": {ado.BUSINESS_VALUE_FIELD: 2}}
    write(row(), row("t2", "9002"), row("t3"), row("t4"))
    monkeypatch.setattr(cli, "_record", lambda *_: pytest.fail("dry run called record"))
    code, lines, err = invoke("--dry-run")
    assert code == 1 and not err
    assert lines[:3] == ["WB: t1 would write", "WB: t2 skipped (has a Value)",
                         "WB: t3 failed (item t3 has no merge record)"]
    assert lines[3].startswith("WB: t4 failed (no state of item t4:")
    assert lines[4:] == ["ADO: 9001 would write 5", "ADO: 9002 skipped (has a Business Value)",
                         "IMPORT: wb would write 1, skipped 1, failed 2; ADO would write 1, skipped 1, failed 0"]
    assert [p.read_bytes() for p in saved] == before
    assert [(m, n) for m, n, *_ in server[2]] == [("GET", "9001"), ("GET", "9002")]


@pytest.mark.parametrize("method, code, reply, reason", [
    ("PATCH", 412, {}, "HTTP 412"), ("GET", 500, {}, "HTTP 500"),
    ("GET", 200, {"fields": {}}, "bad response"), ("GET", 200, {"rev": 1}, "bad response"),
    ("PATCH", 201, {}, "bad response"), ("GET", None, None, "network: RemoteDisconnected"),
    ("GET", 200, {"rev": 1, "fields": {"System.Tags": 5}}, "bad response"),
])
def test_ado_failures_continue(batch, server, method, code, reply, reason):
    _, _, _, _, invoke, seed, write = batch
    seed()
    seed("t2")
    write(row(), row("t2", "9002"))
    server[1][(method, "9001")] = (code, reply)
    result, lines, err = invoke()
    assert result == 1 and not err
    assert lines[-3:] == [f"ADO: 9001 failed ({reason})", "ADO: 9002 written 5",
                           "IMPORT: wb written 2, skipped 0, failed 0; ADO written 1, skipped 0, failed 1"]


def test_no_secret_or_reason_in_output(batch, server):
    _, _, token, _, invoke, seed, write = batch
    reason = "sample" + "-reason-marker"
    body = "sample" + "-response-marker"
    basic = base64.b64encode(f":{token}".encode()).decode()
    seed()
    seed("t2")
    write(row(reason=reason), row("t2", "9002", reason=reason))
    server[1][("GET", "9001")] = (500, {"message": f"{body} {token} {basic} {reason}"})
    code, lines, err = invoke()
    assert code == 1 and any(line == "ADO: 9001 failed (HTTP 500)" for line in lines)
    for _, _, path, headers, patch in server[2]:
        assert headers.pop("Authorization") == f"Basic {basic}"
        for marker in (token, basic, reason, body):
            assert marker not in str((path, headers, patch, lines, err))



def test_reason_with_dash_and_refused_exact_value(batch, server, monkeypatch):
    cfg, _, _, _, invoke, seed, write = batch
    seed()
    seed("t2")
    write(row(reason="-fast"), row("t2", "9002"))
    load = state.load

    def exact_value_after_check(cfg, item):  # an exact Value lands between the check and wb record
        previous = load(cfg, item)
        if item == "t2" and "value" not in previous:
            seed("t2", value={"points": 9, "estimated": False})
        return previous

    monkeypatch.setattr(state, "load", exact_value_after_check)
    assert invoke()[1][:2] == ["WB: t1 written", "WB: t2 skipped (has a Value)"]
    assert load(cfg, "t1")["value"]["reason"] == "-fast"
    assert load(cfg, "t2")["value"] == {"points": 9, "estimated": False}


def test_ado_unexpected_error_continues(batch, server, monkeypatch):
    _, _, _, _, invoke, seed, write = batch
    seed()
    seed("t2")
    write(row(), row("t2", "9002"))
    call = ado._call

    def nested(s, token, method, url, body=None):
        if "/9001?" in url:
            raise RecursionError("deep reply")
        return call(s, token, method, url, body)

    monkeypatch.setattr(ado, "_call", nested)
    assert invoke()[1][-3:] == ["ADO: 9001 failed (error: RecursionError)", "ADO: 9002 written 5",
                                "IMPORT: wb written 2, skipped 0, failed 0; ADO written 1, skipped 0, failed 1"]
