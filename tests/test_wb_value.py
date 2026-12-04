"""the Value of a work item in points 1 to 10."""

from __future__ import annotations

import base64
import datetime as dt
import http.client
import json
import os
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from conftest import ROOT
from wb import ado, events, intake, mcp, notify, run, state
from wb.cli import main
from wb_fakes import SPEC, make_cfg

SHA = "0123456789abcdef0123456789abcdef01234567"

BASE_SPEC = "\n".join(
    x for x in SPEC.read_text(encoding="utf-8").replace("\r\n", "\n").split("\n")
    if not x.startswith("**Value:**")
)
VALUE_LINE = "**Value:** 6 family - saves the family an hour each week"
GOOD_SPEC = BASE_SPEC.replace(
    "**Tests that the item can retire:** none.\n",
    f"**Tests that the item can retire:** none.\n{VALUE_LINE}\n",
    1,
)
MISSING_PROBLEM = "a header line is missing: **Value:**"
BAD_PROBLEM = (
    "a bad value: the Value line must be **Value:** <1-10> "
    "<time | money | risk | family | platform> - <reason>"
)


def _spec_with_value(line: str | None) -> str:
    if line is None:
        return BASE_SPEC
    return BASE_SPEC.replace(
        "**Tests that the item can retire:** none.\n",
        f"**Tests that the item can retire:** none.\n{line}\n",
        1,
    )


def _write_spec(tmp_path: Path, text: str, name: str = "spec.md") -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    p = tmp_path / name
    p.write_bytes(text.encode("utf-8"))
    return p


# --- AC 1: Spec line ---


@pytest.mark.parametrize("category", ["time", "money", "risk", "family", "platform"])
def test_the_value_line_accepts_each_of_the_5_categories(category):
    text = _spec_with_value(f"**Value:** 5 {category} - helpful change")
    problems, fields = intake.check(text.encode("utf-8"), 8)
    assert problems == []
    assert fields["value"] == {"points": 5, "category": category, "reason": "helpful change"}


@pytest.mark.parametrize("points", [1, 10])
def test_the_value_line_accepts_points_1_and_10(points):
    text = _spec_with_value(f"**Value:** {points} platform - boundary check")
    problems, fields = intake.check(text.encode("utf-8"), 8)
    assert problems == []
    assert fields["value"] == {"points": points, "category": "platform", "reason": "boundary check"}
    assert type(fields["value"]["points"]) is int


def test_the_value_line_keeps_inline_code_and_truncates_reason_at_200_chars():
    reason = "use `wb record` " + "x" * 220
    text = _spec_with_value(f"**Value:** 7 time -   {reason}   ")
    problems, fields = intake.check(text.encode("utf-8"), 8)
    assert problems == []
    assert fields["value"]["reason"] == reason[:200]
    assert "`wb record`" in fields["value"]["reason"]
    assert len(fields["value"]["reason"]) == 200

    # A reason made only of inline code is not blank
    only_code = _spec_with_value("**Value:** 3 risk - `secret-scan.sh`")
    problems, fields = intake.check(only_code.encode("utf-8"), 8)
    assert problems == []
    assert fields["value"]["reason"] == "`secret-scan.sh`"


@pytest.mark.parametrize("line", [
    "**Value:** 0 time - zero points",
    "**Value:** 11 time - eleven points",
    "**Value:** 06 time - leading zero",
    "**Value:** -1 time - negative",
    "**Value:** x time - not a number",
    "**Value:** 5 other - unknown category",
    "**Value:** 5 Family - wrong case",
    "**Value:** 5 time",
    "**Value:** 5 time -",
    "**Value:** 5 time -   ",
    "**Value:** 5 time \u2014 en dash",
])
def test_the_value_line_rejects_bad_forms(line):
    problems, fields = intake.check(_spec_with_value(line).encode("utf-8"), 8)
    assert problems == [BAD_PROBLEM]
    assert "value" not in fields


@pytest.mark.parametrize("text", [
    BASE_SPEC,
    BASE_SPEC + "\n```text\n**Value:** 5 time - inside fence\n```\n",
    BASE_SPEC + "\n~~~text\n**Value:** 5 time - inside tilde fence\n~~~\n",
    BASE_SPEC + "\n`**Value:** 5 time - inside inline code`\n",
    BASE_SPEC.replace("**Status:** Checked.", "**Status:** Checked. **Value:** 5 time - mid-line"),
], ids=["missing", "backtick-fence", "tilde-fence", "inline-code", "mid-line"])
def test_the_value_line_requires_a_line_outside_code(text):
    problems, fields = intake.check(text.encode("utf-8"), 8)
    assert problems == [MISSING_PROBLEM]
    assert "value" not in fields


def test_the_value_line_uses_the_last_line_anywhere_in_the_spec():
    # Two valid lines: the last (in an appended section) wins
    two_good = GOOD_SPEC + "\n## Answers to the spec check\n\n**Value:** 9 risk - prevents data loss\n"
    problems, fields = intake.check(two_good.encode("utf-8"), 8)
    assert problems == []
    assert fields["value"] == {"points": 9, "category": "risk", "reason": "prevents data loss"}

    # Bad first line corrected by appended valid line -> passes
    bad_then_good = _spec_with_value("**Value:** bad") + "\n## Answers\n\n**Value:** 4 money - cuts cost\n"
    problems, fields = intake.check(bad_then_good.encode("utf-8"), 8)
    assert problems == []
    assert fields["value"] == {"points": 4, "category": "money", "reason": "cuts cost"}

    # Valid first line followed by bad last line -> fails
    good_then_bad = GOOD_SPEC + "\n## Answers\n\n**Value:** 0 time - oops\n"
    problems, fields = intake.check(good_then_bad.encode("utf-8"), 8)
    assert problems == [BAD_PROBLEM]
    assert "value" not in fields

    # A second line inside a code fence does not override the real line
    with_code_after = GOOD_SPEC + "\n```\n**Value:** 1 time - example\n```\n"
    problems, fields = intake.check(with_code_after.encode("utf-8"), 8)
    assert problems == []
    assert fields["value"] == {"points": 6, "category": "family", "reason": "saves the family an hour each week"}


@pytest.mark.parametrize("example", [
    # a 4-backtick fence holds a nested 3-backtick fence: the inner fence does not close the outer one
    "````markdown\n```text\nsome code\n```\n**Value:** 10 risk - fenced example\n````\n",
    "````markdown\n```\n**Value:** 10 risk - fenced example\n```\n````\n",
    # the same with tildes
    "~~~~markdown\n~~~text\nsome code\n~~~\n**Value:** 10 risk - fenced example\n~~~~\n",
    "~~~~markdown\n~~~\n**Value:** 10 risk - fenced example\n~~~\n~~~~\n",
    # a fence line with an info string does not close the fence
    "```\n```text\n**Value:** 10 risk - fenced example\n```\n",
    "~~~\n~~~text\n**Value:** 10 risk - fenced example\n~~~\n",
    "```\n```~\n**Value:** 10 risk - fenced example\n```\n",
    # a fence of the other character does not close the fence
    "```\n~~~\n**Value:** 10 risk - fenced example\n```\n",
    "~~~\n```\n**Value:** 10 risk - fenced example\n~~~\n",
], ids=["nested-backtick", "nested-backtick-opener", "nested-tilde", "nested-tilde-opener", "info-backtick", "info-tilde", "stray-char", "tilde-in-backtick", "backtick-in-tilde"])
def test_a_value_line_in_a_fenced_example_does_not_override_the_real_line(example):
    text = GOOD_SPEC + "\n## Example\n\n" + example
    problems, fields = intake.check(text.encode("utf-8"), 8)
    assert problems == []
    assert fields["value"] == {"points": 6, "category": "family", "reason": "saves the family an hour each week"}


@pytest.mark.parametrize("fence,closer", [
    ("````", "````"), ("````", "`````"), ("```", "```  "), ("~~~~", "~~~~"), ("~~~", "  ~~~~~"),
], ids=["same-length", "longer", "trailing-space", "tilde", "indented-longer-tilde"])
def test_a_closing_fence_of_the_same_character_and_at_least_the_length_ends_the_code(fence, closer):
    # After a valid closer, a Value line is outside code again and wins
    text = GOOD_SPEC + f"\n{fence}text\n**Value:** 1 time - example\n{closer}\n\n**Value:** 9 risk - after the fence\n"
    problems, fields = intake.check(text.encode("utf-8"), 8)
    assert problems == []
    assert fields["value"] == {"points": 9, "category": "risk", "reason": "after the fence"}


def test_without_code_keeps_the_open_fence_for_every_caller():
    # live_steps reads through without_code too: a nested fence keeps its line in code
    text = "# A\n\n**Live steps:** none\n\n````\n```\n```\n**Live steps:** a deploy\n````\n"
    assert intake.live_steps(text) is False
    assert intake.without_code("````\n```\nx\n````\ny") == ["", "", "", "", "y"]


@pytest.mark.parametrize("spec_text,expected", [
    (BASE_SPEC, MISSING_PROBLEM),
    (_spec_with_value("**Value:** 11 platform - too high"), BAD_PROBLEM),
], ids=["missing", "bad"])
def test_wb_intake_and_mcp_wb_intake_refuse_missing_or_bad_value(tmp_path, capsys, spec_text, expected):
    cfg, personas = make_cfg(tmp_path)
    p = _write_spec(tmp_path, spec_text)
    code = main(["intake", str(p), "--id", "7"], cfg=cfg, personas=personas)
    out = capsys.readouterr().out.splitlines()
    assert code == 1
    assert out == [expected, "WB: INTAKE REFUSE 7 - 1 problems"]
    assert not state.exists(cfg, "7")

    text, is_error = mcp.call("wb_intake", {"id": "8", "spec": spec_text}, cfg=cfg, personas=personas)
    assert is_error is True
    assert "WB: INTAKE REFUSE 8 - 1 problems" in text
    assert expected in text
    assert not state.exists(cfg, "8")


# --- AC 2: Storage and events ---


def _events(cfg) -> list[dict]:
    path = state.home(cfg) / events.FILE
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_intake_stores_and_replaces_value_and_writes_intake_event(tmp_path, capsys):
    cfg, personas = make_cfg(tmp_path)
    p = _write_spec(tmp_path, GOOD_SPEC)
    assert main(["intake", str(p), "--id", "7"], cfg=cfg, personas=personas) == 0
    st = state.load(cfg, "7")
    assert st["value"] == {"points": 6, "category": "family", "reason": "saves the family an hour each week"}
    evs = [e for e in _events(cfg) if e["kind"] == "intake"]
    assert len(evs) == 1
    assert evs[0]["value_points"] == 6 and evs[0]["value_category"] == "family"
    assert "value_estimated" not in evs[0]

    # Put the item into waiting with an estimated flag; a new intake replaces it and drops estimated
    st.update(status="waiting", question={"case": 2, "text": "q", "run_folder": None})
    st["value"]["estimated"] = True
    state.save(cfg, st)
    p2 = _write_spec(tmp_path, _spec_with_value("**Value:** 8 risk - closes a security gap"), "spec2.md")
    assert main(["intake", str(p2), "--id", "7"], cfg=cfg, personas=personas) == 0
    st2 = state.load(cfg, "7")
    assert st2["value"] == {"points": 8, "category": "risk", "reason": "closes a security gap"}
    assert "estimated" not in st2["value"]
    evs = [e for e in _events(cfg) if e["kind"] == "intake"]
    assert [(e["value_points"], e["value_category"]) for e in evs] == [(6, "family"), (8, "risk")]


@pytest.mark.parametrize("stored,expected", [
    ({"points": 6, "category": "family", "reason": "helps"}, {"value_points": 6, "value_category": "family"}),
    ({"points": 4, "category": "time", "reason": "est", "estimated": True},
     {"value_points": 4, "value_category": "time", "value_estimated": True}),
    (None, {}),
], ids=["intake-value", "estimated-value", "no-value"])
def test_the_merge_event_from_record_merge_carries_value_fields(tmp_path, capsys, stored, expected):
    cfg, personas = make_cfg(tmp_path)
    st = state.new("7")
    st.update(stage="delivery", status="ready", limits={"usd": 40.0, "hours": 2.0, "rounds": 2})
    if stored is not None:
        st["value"] = stored
    state.save(cfg, st)
    assert main(["record", "7", "merge", "--sha", SHA, "--by", "main"], cfg=cfg, personas=personas) == 0
    (ev,) = [e for e in _events(cfg) if e["kind"] == "merge"]
    for key in ("value_points", "value_category", "value_estimated"):
        if key in expected:
            assert ev[key] == expected[key]
        else:
            assert key not in ev


@pytest.mark.parametrize("stored,expected", [
    ({"points": 6, "category": "family", "reason": "helps"}, {"value_points": 6, "value_category": "family"}),
    ({"points": 3, "category": "money", "reason": "est", "estimated": True},
     {"value_points": 3, "value_category": "money", "value_estimated": True}),
    (None, {}),
], ids=["intake-value", "estimated-value", "no-value"])
def test_the_merge_event_from_deliver_carries_value_fields(tmp_path, monkeypatch, capsys, stored, expected):
    import test_wb_deliver

    spec_file = _write_spec(tmp_path / "specs", GOOD_SPEC)
    monkeypatch.setattr(test_wb_deliver, "SPEC", spec_file)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    item = test_wb_deliver.Item(run_dir, monkeypatch)
    st = state.load(item.cfg, "7")
    if stored is None:
        st.pop("value", None)
    else:
        st["value"] = stored
    state.save(item.cfg, st)
    assert main(["deliver", "7", "--foreground"], cfg=item.cfg, personas=item.personas) == 0
    (ev,) = [e for e in _events(item.cfg) if e["kind"] == "merge"]
    for key in ("value_points", "value_category", "value_estimated"):
        if key in expected:
            assert ev[key] == expected[key]
        else:
            assert key not in ev


# --- AC 3: Status ---


def _status_item(tmp_path, value=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg, personas = make_cfg(tmp_path)
    st = state.new("7")
    st.update(stage="build", status="running", limits={"usd": 40.0, "hours": 2.0, "rounds": 2},
              steps=[{"n": 1, "stage": "spec-check", "role": "spec-checker", "runner": "fake",
                      "run_folder": "/runs/1", "status": "OK", "last_line": "SPEC-CHECK 7: GO",
                      "reason": None, "usd": 0.5, "seconds": 10.0,
                      "tokens": {"input": 1, "cache_read": 0, "cache_write": 0, "output": 1},
                      "head_before": None, "head_after": None, "outcome": None}])
    if value is not None:
        st["value"] = value
    state.save(cfg, st)
    return cfg, personas


def test_status_detail_shows_value_estimated_and_absent_and_leaves_list_and_json_unchanged(tmp_path, capsys):
    # No value: baseline
    cfg_none, personas = _status_item(tmp_path / "none")
    assert main(["status", "7"], cfg=cfg_none, personas=personas) == 0
    lines_none = capsys.readouterr().out.splitlines()
    assert not any(x.startswith("  value:") for x in lines_none)
    assert lines_none[1].startswith("  step 1:")
    assert main(["status"], cfg=cfg_none, personas=personas) == 0
    list_none = capsys.readouterr().out
    assert main(["status", "7", "--json"], cfg=cfg_none, personas=personas) == 0
    json_none = capsys.readouterr().out

    # Intake value
    cfg_val, personas = _status_item(tmp_path / "val", {"points": 6, "category": "family", "reason": "helps"})
    assert main(["status", "7"], cfg=cfg_val, personas=personas) == 0
    lines_val = capsys.readouterr().out.splitlines()
    assert lines_val[0] == lines_none[0]
    assert lines_val[1] == "  value: 6 family"
    assert lines_val[2:] == lines_none[1:]
    assert main(["status"], cfg=cfg_val, personas=personas) == 0
    assert capsys.readouterr().out == list_none
    assert main(["status", "7", "--json"], cfg=cfg_val, personas=personas) == 0
    assert capsys.readouterr().out == json_none

    # Estimated value
    cfg_est, personas = _status_item(tmp_path / "est",
                                     {"points": 6, "category": "family", "reason": "est", "estimated": True})
    assert main(["status", "7"], cfg=cfg_est, personas=personas) == 0
    lines_est = capsys.readouterr().out.splitlines()
    assert lines_est[0] == lines_none[0]
    assert lines_est[1] == "  value: 6 family (estimated)"
    assert lines_est[2:] == lines_none[1:]
    assert main(["status"], cfg=cfg_est, personas=personas) == 0
    assert capsys.readouterr().out == list_none
    assert main(["status", "7", "--json"], cfg=cfg_est, personas=personas) == 0
    assert capsys.readouterr().out == json_none


# --- AC 4: ADO ---


class _FakeValueAdo:
    """Minimal local HTTP server supporting System.State and Microsoft.VSTS.Common.BusinessValue."""

    def __init__(self):
        self.items: dict[str, dict] = {}
        self.requests: list[tuple] = []
        self.answer: dict[str, tuple[int, bytes]] = {}
        self.before_patch = None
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
                fake.requests.append((method, self.path, dict(self.headers), body))
                if method in fake.answer:
                    code, data = fake.answer[method]
                    return self._send(code, data)
                m = re.fullmatch(r"/example/Example%20Project/_apis/wit/workitems/([0-9]+)\?api-version=7\.1",
                                 self.path)
                item = fake.items.get(m.group(1)) if m else None
                if item is None:
                    return self._send(404, b'{"message": "no such item"}')
                if method == "PATCH":
                    if fake.before_patch:
                        fake.before_patch(item, body)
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
                        raise AssertionError(f"unexpected patch path: {add['path']}")
                fields = {"System.State": item["state"]}
                if "value" in item:
                    fields["Microsoft.VSTS.Common.BusinessValue"] = item["value"]
                self._send(200, json.dumps({"id": int(m.group(1)), "rev": item["rev"], "fields": fields}).encode())

            def do_GET(self):
                self._handle("GET")

            def do_PATCH(self):
                self._handle("PATCH")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def fake_ado(monkeypatch):
    f = _FakeValueAdo()
    monkeypatch.setattr(ado, "_connect", lambda timeout: http.client.HTTPConnection("127.0.0.1", f.port,
                                                                                    timeout=timeout))
    yield f
    f.server.shutdown()
    f.server.server_close()


def _ado_on(cfg: dict, tmp_path: Path) -> str:
    token = "wbtest" + uuid.uuid4().hex
    path = tmp_path / "secrets" / "ado-token"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token + "\n", encoding="utf-8")
    path.chmod(0o600)
    cfg["ado"] = {"enabled": True, "org_url": "https://dev.azure.com/example/", "project": "Example Project",
                  "token_file": str(path), "timeout_seconds": 2}
    state.home(cfg).mkdir(parents=True, exist_ok=True)
    return token


def test_ado_business_value_runs_after_intake_sync_and_writes_when_different(tmp_path, fake_ado, capsys):
    cfg, personas = make_cfg(tmp_path)
    _ado_on(cfg, tmp_path)
    fake_ado.items["7"] = {"state": "New", "rev": 1}
    p = _write_spec(tmp_path, GOOD_SPEC)
    assert main(["intake", str(p), "--id", "7"], cfg=cfg, personas=personas) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "WB: INTAKE OK 7"
    assert [(m, b) for m, _, _, b in fake_ado.requests] == [
        ("GET", None),
        ("PATCH", [{"op": "test", "path": "/rev", "value": 1},
                   {"op": "add", "path": "/fields/System.State", "value": "Approved"}]),
        ("GET", None),
        ("PATCH", [{"op": "test", "path": "/rev", "value": 2},
                   {"op": "add", "path": "/fields/Microsoft.VSTS.Common.BusinessValue", "value": 6}]),
    ]
    assert fake_ado.items["7"] == {"state": "Approved", "rev": 3, "value": 6}
    # ado.json keeps only what ado.sync wrote (rev 2, not changed by business_value)
    assert json.loads((state.item_dir(cfg, "7") / ado.FILE).read_text(encoding="utf-8")) == {
        "set": "Approved", "rev": 2
    }
    assert [e for e in _events(cfg) if e["kind"] in ("ado_failed", "ado_held")] == []


def test_ado_business_value_writes_in_closed_state_without_changing_ado_json(tmp_path, fake_ado):
    cfg, _ = make_cfg(tmp_path)
    _ado_on(cfg, tmp_path)
    fake_ado.items["7"] = {"state": "Done", "rev": 5, "value": 4}
    ado_path = state.item_dir(cfg, "7") / ado.FILE
    state.write_json(ado_path, {"set": "In Review", "rev": 4})
    before = ado_path.read_bytes()
    assert ado.business_value(cfg, "7", 6) == "6"
    assert [m for m, _, _, _ in fake_ado.requests] == ["GET", "PATCH"]
    assert fake_ado.items["7"]["value"] == 6 and fake_ado.items["7"]["rev"] == 6
    assert ado_path.read_bytes() == before
    assert _events(cfg) == []


@pytest.mark.parametrize("existing", [6, 6.0])
def test_ado_business_value_skips_patch_when_equal(tmp_path, fake_ado, existing):
    cfg, _ = make_cfg(tmp_path)
    _ado_on(cfg, tmp_path)
    fake_ado.items["7"] = {"state": "Approved", "rev": 3, "value": existing}
    assert ado.business_value(cfg, "7", 6) == "6"
    assert [m for m, _, _, _ in fake_ado.requests] == ["GET"]
    assert fake_ado.items["7"]["rev"] == 3
    assert _events(cfg) == []


def test_ado_business_value_does_not_treat_bool_true_as_points_1(tmp_path, fake_ado):
    cfg, _ = make_cfg(tmp_path)
    _ado_on(cfg, tmp_path)
    fake_ado.items["7"] = {"state": "Approved", "rev": 3, "value": True}
    assert ado.business_value(cfg, "7", 1) == "1"
    assert [m for m, _, _, _ in fake_ado.requests] == ["GET", "PATCH"]
    assert fake_ado.items["7"]["value"] == 1 and type(fake_ado.items["7"]["value"]) is int


@pytest.mark.parametrize("table", [None, {"enabled": False}, {}])
def test_ado_business_value_off_makes_no_call_and_no_event(tmp_path, fake_ado, table):
    cfg, _ = make_cfg(tmp_path)
    if table is not None:
        cfg["ado"] = table
    assert ado.business_value(cfg, "7", 6) == ""
    assert fake_ado.requests == [] and _events(cfg) == []


@pytest.mark.parametrize("item_id", ["830a", "7-a", ""])
def test_ado_business_value_part_id_makes_no_call_and_no_event(tmp_path, fake_ado, item_id):
    cfg, _ = make_cfg(tmp_path)
    cfg["ado"] = {"enabled": "not even checked"}
    assert ado.business_value(cfg, item_id, 6) == ""
    assert fake_ado.requests == [] and _events(cfg) == []


def test_ado_business_value_http_412_logs_ado_failed_and_intake_still_succeeds(tmp_path, fake_ado, capsys):
    cfg, personas = make_cfg(tmp_path)
    _ado_on(cfg, tmp_path)
    fake_ado.items["7"] = {"state": "Approved", "rev": 2, "value": 4}
    # Bump rev right before the BusinessValue PATCH so sync succeeds (equal) and value PATCH gets 412
    fake_ado.before_patch = lambda item, body: item.update(rev=item["rev"] + 1)
    p = _write_spec(tmp_path, GOOD_SPEC)
    assert main(["intake", str(p), "--id", "7"], cfg=cfg, personas=personas) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "WB: INTAKE OK 7"
    failed = [e for e in _events(cfg) if e["kind"] == "ado_failed"]
    assert len(failed) == 1
    assert (failed[0]["transition"], failed[0]["state"], failed[0]["ado_state"], failed[0]["reason"]) == (
        "value", "6", "4", "HTTP 412"
    )


def test_ado_business_value_absent_field_has_null_ado_state_on_patch_failure(tmp_path, fake_ado):
    cfg, _ = make_cfg(tmp_path)
    _ado_on(cfg, tmp_path)
    fake_ado.items["7"] = {"state": "Approved", "rev": 2}
    fake_ado.answer["PATCH"] = (412, b"{}")
    assert ado.business_value(cfg, "7", 6) == "failed (HTTP 412)"
    (ev,) = [e for e in _events(cfg) if e["kind"] == "ado_failed"]
    assert (ev["transition"], ev["state"], ev["ado_state"], ev["reason"]) == ("value", "6", None, "HTTP 412")


def test_ado_business_value_bad_config_and_token_clean(tmp_path, fake_ado, capsys):
    cfg, personas = make_cfg(tmp_path)
    token = _ado_on(cfg, tmp_path)
    cfg["ado"]["org_url"] = "http://dev.azure.com/example/"
    p = _write_spec(tmp_path, GOOD_SPEC)
    assert main(["intake", str(p), "--id", "7"], cfg=cfg, personas=personas) == 0
    failed = [e for e in _events(cfg) if e["kind"] == "ado_failed"]
    assert [(e["transition"], e["state"], e["ado_state"], e["reason"]) for e in failed] == [
        ("intake", None, None, "config: org_url"),
        ("value", "6", None, "config: org_url"),
    ]
    assert fake_ado.requests == []

    # Token echoed in BusinessValue field never leaks into events.jsonl
    (tmp_path / "tok").mkdir(parents=True, exist_ok=True)
    cfg2, _ = make_cfg(tmp_path / "tok")
    token2 = _ado_on(cfg2, tmp_path / "tok")
    basic2 = base64.b64encode(f":{token2}".encode()).decode()
    echoed = f"4 {token2} Basic {basic2}"
    fake_ado.answer["GET"] = (200, json.dumps({"rev": "bad", "fields": {
        "Microsoft.VSTS.Common.BusinessValue": echoed
    }}).encode())
    assert ado.business_value(cfg2, "7", 6) == "failed (bad response)"
    (ev,) = [e for e in _events(cfg2) if e["kind"] == "ado_failed"]
    assert ev["ado_state"] == "4 *** Basic ***"
    raw_log = (state.home(cfg2) / events.FILE).read_text(encoding="utf-8")
    assert token2 not in raw_log and basic2 not in raw_log


def test_ado_business_value_names_only_the_class_of_an_unexpected_error(tmp_path, fake_ado, monkeypatch):
    cfg, _ = make_cfg(tmp_path)
    _ado_on(cfg, tmp_path)

    def boom(*a, **k):
        raise ValueError("a detail that can quote the request")

    monkeypatch.setattr(ado, "_call", boom)
    assert ado.business_value(cfg, "7", 6) == "failed (error: ValueError)"
    (ev,) = [e for e in _events(cfg) if e["kind"] == "ado_failed"]
    assert (ev["transition"], ev["state"], ev["ado_state"], ev["reason"]) == ("value", "6", None, "error: ValueError")


# --- AC 5: value-check ---


def _record(cfg, *args, item_id="7") -> int:
    try:
        return main(["record", item_id, *args], cfg=cfg, personas={"roles": {}})
    except SystemExit as e:
        return e.code


def _merged_state(tmp_path, item_id="7", value=None):
    cfg, _ = make_cfg(tmp_path)
    st = state.new(item_id)
    st.update(stage="delivery", status="ready", limits={"usd": 40.0, "hours": 2.0, "rounds": 2},
              records={"merge": {"sha": SHA, "time": "2026-11-20T00:00:00Z", "by": "main"}})
    if value is not None:
        st["value"] = value
    state.save(cfg, st)
    return cfg


def test_value_check_appends_entries_and_events(tmp_path, capsys):
    cfg = _merged_state(tmp_path)
    assert _record(cfg, "value-check", "--points", "1", "--note", "  saved   time\tweekly  ") == 0
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD OK 7 value-check"]
    assert _record(cfg, "value-check", "--points", "10", "--note", "x" * 200) == 0
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD OK 7 value-check"]

    checks = state.load(cfg, "7")["records"]["value_checks"]
    assert len(checks) == 2
    assert all(set(c) == {"points", "note", "time"} and c["time"].endswith("Z") for c in checks)
    assert [(c["points"], c["note"]) for c in checks] == [(1, "saved time weekly"), (10, "x" * 200)]
    assert all(type(c["points"]) is int for c in checks)

    evs = _events(cfg)
    assert [(e["kind"], e["item"], e["value_points"], e["note"]) for e in evs] == [
        ("value_check", "7", 1, "saved time weekly"),
        ("value_check", "7", 10, "x" * 200),
    ]


@pytest.mark.parametrize("args", [
    ["value-check", "--points", "0", "--note", "ok"],
    ["value-check", "--points", "11", "--note", "ok"],
    ["value-check", "--points", "05", "--note", "ok"],
    ["value-check", "--points", "x", "--note", "ok"],
    ["value-check", "--note", "ok"],
    ["value-check", "--points", "5"],
    ["value-check", "--points", "5", "--note", ""],
    ["value-check", "--points", "5", "--note", "   \t  "],
    ["value-check", "--points", "5", "--note", "x" * 201],
])
def test_value_check_usage_errors_write_nothing(tmp_path, capsys, args):
    cfg = _merged_state(tmp_path)
    path = state.item_dir(cfg, "7") / "state.json"
    before = path.read_bytes()
    assert _record(cfg, *args) == 2
    out, err = capsys.readouterr()
    assert out == "" and "record id value-check: error:" in err
    assert path.read_bytes() == before
    assert _events(cfg) == []


def test_value_check_refuses_without_merge_record_and_during_active_run(tmp_path, capsys):
    cfg, _ = make_cfg(tmp_path)
    st = state.new("7")
    st.update(stage="delivery", status="ready", limits={"usd": 40.0, "hours": 2.0, "rounds": 2})
    state.save(cfg, st)
    path = state.item_dir(cfg, "7") / "state.json"
    before = path.read_bytes()

    assert _record(cfg, "value-check", "--points", "5", "--note", "too early") == 1
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD REFUSE 7 - item 7 has no merge record"]
    assert path.read_bytes() == before and _events(cfg) == []

    # Active run refuses (even on a merged item)
    st["records"]["merge"] = {"sha": SHA, "time": "2026-11-20T00:00:00Z", "by": "main"}
    state.save(cfg, st)
    before = path.read_bytes()
    lock = run.lock_path(cfg, "7")
    lock.write_text(json.dumps({"pid": os.getpid(), "token": run.start_token(os.getpid())}), encoding="utf-8")
    assert _record(cfg, "value-check", "--points", "5", "--note", "busy") == 1
    assert capsys.readouterr().out.splitlines() == [f"WB: RECORD REFUSE 7 - a run is going (pid {os.getpid()})"]
    assert path.read_bytes() == before and _events(cfg) == []


# --- AC 6: Estimated value ---


def test_record_value_sets_replaces_and_idempotent_repeat_writes_nothing(tmp_path, fake_ado, capsys):
    cfg = _merged_state(tmp_path)
    _ado_on(cfg, tmp_path)
    fake_ado.items["7"] = {"state": "Done", "rev": 1}

    # Initial set (joins whitespace in reason, makes no ADO call)
    assert _record(cfg, "value", "--points", "6", "--category", "family",
                   "--reason", "  helps   everyone\teach week  ", "--estimated") == 0
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD OK 7 value"]
    assert state.load(cfg, "7")["value"] == {
        "points": 6, "category": "family", "reason": "helps everyone each week", "estimated": True
    }
    assert _events(cfg) == [{
        "v": 1, "time": _events(cfg)[0]["time"], "kind": "value", "item": "7",
        "value_points": 6, "value_category": "family", "reason": "helps everyone each week", "estimated": True,
    }]
    assert fake_ado.requests == []

    # Exact repeat (after whitespace joining): OK, no write (mtime and bytes unchanged), no new event
    path = state.item_dir(cfg, "7") / "state.json"
    os.utime(path, (1_700_000_000, 1_700_000_000))
    before_mtime = path.stat().st_mtime_ns
    before_bytes = path.read_bytes()
    assert _record(cfg, "value", "--points", "6", "--category", "family",
                   "--reason", "helps everyone each week", "--estimated") == 0
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD OK 7 value"]
    assert path.stat().st_mtime_ns == before_mtime and path.read_bytes() == before_bytes
    assert len(_events(cfg)) == 1

    # Another estimated value (different points / category / reason) replaces it and writes 1 event
    assert _record(cfg, "value", "--points", "7", "--category", "platform",
                   "--reason", "unblocks imports", "--estimated") == 0
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD OK 7 value"]
    assert state.load(cfg, "7")["value"] == {
        "points": 7, "category": "platform", "reason": "unblocks imports", "estimated": True
    }
    assert len(_events(cfg)) == 2
    assert _events(cfg)[1]["value_points"] == 7 and _events(cfg)[1]["value_category"] == "platform"

    # Only the reason differs: still another Value, so it replaces it and writes 1 event
    assert _record(cfg, "value", "--points", "7", "--category", "platform",
                   "--reason", "unblocks the import", "--estimated") == 0
    assert state.load(cfg, "7")["value"]["reason"] == "unblocks the import"
    assert len(_events(cfg)) == 3 and _events(cfg)[2]["reason"] == "unblocks the import"
    assert fake_ado.requests == []


@pytest.mark.parametrize("category", ["time", "money", "risk", "family", "platform"])
def test_record_value_accepts_all_5_categories_and_200_char_reason(tmp_path, category):
    cfg = _merged_state(tmp_path)
    assert _record(cfg, "value", "--points", "10", "--category", category,
                   "--reason", "r" * 200, "--estimated") == 0
    assert state.load(cfg, "7")["value"] == {
        "points": 10, "category": category, "reason": "r" * 200, "estimated": True
    }


@pytest.mark.parametrize("args", [
    ["value", "--category", "time", "--reason", "ok", "--estimated"],
    ["value", "--points", "0", "--category", "time", "--reason", "ok", "--estimated"],
    ["value", "--points", "11", "--category", "time", "--reason", "ok", "--estimated"],
    ["value", "--points", "5", "--reason", "ok", "--estimated"],
    ["value", "--points", "5", "--category", "other", "--reason", "ok", "--estimated"],
    ["value", "--points", "5", "--category", "Family", "--reason", "ok", "--estimated"],
    ["value", "--points", "5", "--category", "time", "--estimated"],
    ["value", "--points", "5", "--category", "time", "--reason", "", "--estimated"],
    ["value", "--points", "5", "--category", "time", "--reason", "   ", "--estimated"],
    ["value", "--points", "5", "--category", "time", "--reason", "x" * 201, "--estimated"],
    ["value", "--points", "5", "--category", "time", "--reason", "ok"],
])
def test_record_value_usage_errors_write_nothing(tmp_path, capsys, args):
    cfg = _merged_state(tmp_path)
    path = state.item_dir(cfg, "7") / "state.json"
    before = path.read_bytes()
    assert _record(cfg, *args) == 2
    out, err = capsys.readouterr()
    assert out == "" and "record id value: error:" in err
    assert path.read_bytes() == before
    assert _events(cfg) == []


def test_record_value_refusal_order_busy_then_no_merge_then_non_estimated(tmp_path, capsys):
    cfg, _ = make_cfg(tmp_path)
    st = state.new("7")
    st.update(stage="delivery", status="ready", limits={"usd": 40.0, "hours": 2.0, "rounds": 2},
              value={"points": 5, "category": "time", "reason": "from intake"})
    state.save(cfg, st)
    path = state.item_dir(cfg, "7") / "state.json"
    before = path.read_bytes()

    # 1. Active run comes first (even without merge record)
    lock = run.lock_path(cfg, "7")
    lock.write_text(json.dumps({"pid": os.getpid(), "token": run.start_token(os.getpid())}), encoding="utf-8")
    assert _record(cfg, "value", "--points", "6", "--category", "family", "--reason", "x", "--estimated") == 1
    assert capsys.readouterr().out.splitlines() == [f"WB: RECORD REFUSE 7 - a run is going (pid {os.getpid()})"]
    assert path.read_bytes() == before and _events(cfg) == []
    lock.unlink()

    # 2. No merge record comes before non-estimated value refusal
    assert _record(cfg, "value", "--points", "6", "--category", "family", "--reason", "x", "--estimated") == 1
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD REFUSE 7 - item 7 has no merge record"]
    assert path.read_bytes() == before and _events(cfg) == []

    # 3. Merged item with non-estimated value is refused
    st["records"]["merge"] = {"sha": SHA, "time": "2026-11-20T00:00:00Z", "by": "main"}
    state.save(cfg, st)
    before = path.read_bytes()
    assert _record(cfg, "value", "--points", "6", "--category", "family", "--reason", "x", "--estimated") == 1
    assert capsys.readouterr().out.splitlines() == ["WB: RECORD REFUSE 7 - item 7 has a value that is not estimated"]
    assert path.read_bytes() == before and _events(cfg) == []

    # 4. Active run also refuses an exact repeat on an estimated value
    st["value"] = {"points": 6, "category": "family", "reason": "x", "estimated": True}
    state.save(cfg, st)
    lock.write_text(json.dumps({"pid": os.getpid(), "token": run.start_token(os.getpid())}), encoding="utf-8")
    assert _record(cfg, "value", "--points", "6", "--category", "family", "--reason", "x", "--estimated") == 1
    assert capsys.readouterr().out.splitlines() == [f"WB: RECORD REFUSE 7 - a run is going (pid {os.getpid()})"]
    assert _events(cfg) == []


# --- AC 7: Notify ---


def test_notify_skips_value_and_pushes_value_check_as_fyi(tmp_path, monkeypatch):
    assert "value" in notify.QUIET_KINDS
    assert "value_check" not in notify.QUIET_KINDS

    cfg, _ = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
    cfg["notify"] = {"command": ["unused"], "page_url": "", "quiet": "22:00-06:30",
                     "digests": ["07:00", "19:00"], "fyi_minutes": 30, "remind_hours": 4}
    state.home(cfg).mkdir(parents=True, exist_ok=True)
    pushes = []
    monkeypatch.setattr(notify, "send", lambda cmd, push: pushes.append(push))
    t8 = dt.datetime(2026, 11, 16, 8, tzinfo=ZoneInfo("America/North_Dakota/Center")).astimezone(dt.timezone.utc)
    assert notify.run(cfg, t8) == (0, 0, 0)  # initialize offset

    events.append(cfg, "value", "7", value_points=6, value_category="family", reason="est", estimated=True)
    events.append(cfg, "value_check", "7", value_points=7, note="still useful")
    assert notify.run(cfg, t8 + dt.timedelta(minutes=2)) == (1, 0, 0)
    assert len(pushes) == 1
    assert pushes[0]["priority"] == "low"
    assert pushes[0]["body"] == "#7 value_check"
    assert "#7 value\n" not in pushes[0]["body"] and pushes[0]["body"] != "#7 value"


# --- AC 8: Docs ---


def test_docs_specs_has_value_header_rubric_and_workflow():
    text = (ROOT / "docs" / "specs.md").read_text(encoding="utf-8")
    template = text.split("```markdown\n", 1)[1].split("\n```", 1)[0]
    header = template[:template.index("## Story")]
    assert "**Value:**" in header
    for phrase in (
        "1-2",
        "cosmetic, or a small help for 1 person",
        "3-4",
        "removes a repeated small manual step, or fixes a fault that someone works around",
        "5-6",
        "saves about 1 hour a week",
        "7-8",
        "removes a class of failure or wait",
        "9-10",
        "removes a risk of loss (data, money, a secret), or unblocks many later items",
        "main session estimates",
        "correct",
        "value-check",
        "2 weeks",
    ):
        assert phrase in text, phrase


def test_docs_spec_lint_plugin_readme_ado_setup_and_events_docstring():
    from wb import cli

    lint = (ROOT / "prompts" / "spec-lint.md").read_text(encoding="utf-8")
    assert "8 kinds" in lint and "7 kinds" not in lint
    checklist = lint.split("## Checklist", 1)[1].split("\n## ", 1)[0]
    sections = re.split(r"(?m)^### ", checklist)[1:]
    assert sections[-2].splitlines()[0].strip() == "Value"
    assert "**Look for:**" in sections[-2] and "**Fix:**" in sections[-2] and "rubric" in sections[-2]
    assert sections[-1].splitlines()[0].strip() == "Live facts"

    plugin_intake = (ROOT / "plugin" / "commands" / "intake.md").read_text(encoding="utf-8")
    assert "**Value:**" in plugin_intake

    readme = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    for need in (
        "python -m wb record <id> value-check",
        "python -m wb record <id> value ",
        "`value_checks`",
        "`value_check`",
        "`value_points`",
        "`value_category`",
        "`value_estimated`",
        "`Microsoft.VSTS.Common.BusinessValue`",
    ):
        assert need in readme, need

    ado_setup = (ROOT / "docs" / "ado-setup.md").read_text(encoding="utf-8")
    assert "Microsoft.VSTS.Common.BusinessValue" in ado_setup

    assert events.__doc__
    for need in ("value_points", "value_category", "value_estimated", "value_check", "value ("):
        assert need in events.__doc__, need

    assert cli.__doc__
    assert "value-check" in cli.__doc__ and "record <id> value " in cli.__doc__







