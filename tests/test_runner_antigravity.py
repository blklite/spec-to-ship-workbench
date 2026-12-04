"""The Antigravity adapter: `agy` in print mode for Gemini 4 Neon, read-only, in its wrap.

The stream of 1 real review run is tests/fixtures/antigravity/stream-726.jsonl (cleaned); the
other streams are synthetic. A fake `agy` on PATH prints them through runner.step.
"""

from __future__ import annotations

import json

import pytest

import runner_fakes
from conftest import ROOT
from runner import UsageError, adapters
from runner.adapters import antigravity
from runner.step import run_step

FIX = ROOT / "tests" / "fixtures" / "antigravity"
PROMPT = "The last line of your reply is exactly\n\n```\nCODE-REVIEW: <verdict>\n```\n"
MODEL = "gemini-4-neon-high"


def table(**kw) -> dict:
    return {"adapter": "antigravity", "model": MODEL, **kw}


def ev(**step) -> dict:
    return {"event": "step_update", "step_update": {"conversation_id": "c", **step}}


def stream(status="SUCCESS", response="I read the diff.\n\nCODE-REVIEW: no findings", read=True, result=True,
           usage=None) -> str:
    """A synthetic stream with the counts of 1 review run: 276,797 in, 1,425,077 cache read, 34,232 out of
    which 30,000 thinking."""
    usage = usage or {"input_tokens": 276797, "output_tokens": 34232, "thinking_tokens": 30000,
                      "cache_read_tokens": 1425077, "total_tokens": 311029}
    events = [{"event": "init", "conversation_id": "c", "init": {"model": MODEL}},
              ev(step_index=0, state="DONE", step_type="user_input")]
    if read:
        events += [ev(step_index=1, state="ACTIVE", step_type="tool", tool_name="read_file",
                      tool_info={"name": "read_file", "parameters": {"Path": "/w/a.py"}}),
                   ev(step_index=1, state="DONE", step_type="tool", tool_name="read_file")]
    events += [ev(step_index=2, state="ACTIVE", step_type="agent_response", text_delta="I read the diff.\n\n"),
               ev(step_index=2, state="DONE", step_type="agent_response", text_delta="CODE-REVIEW: no findings",
                  usage=usage)]
    if result:
        events.append({"event": "result", "result": {"conversation_id": "c", "status": status, "response": response,
                                                     "duration_seconds": 12.5, "num_turns": 1, "usage": usage}})
    return "".join(json.dumps(e) + "\n" for e in events)


@pytest.fixture
def work(tmp_path, monkeypatch):
    (tmp_path / "work").mkdir()
    (tmp_path / "prompt.md").write_text(PROMPT, encoding="utf-8")
    runner_fakes.install(monkeypatch, tmp_path, "agy")
    runner_fakes.output(monkeypatch, tmp_path, stream())
    (tmp_path / "wrap.txt").write_text(runner_fakes.install_wrap(monkeypatch, tmp_path), encoding="utf-8")
    return tmp_path


def run(work, t=None):
    """1 step through a fake wrap that passes the prompt on to the fake agy."""
    t = {"wrap": [(work / "wrap.txt").read_text(encoding="utf-8")], **(t or table(require_reads=True))}
    return run_step(work / "work", work / "prompt.md", 60, "neon", work / "run", cfg={"runners": {"neon": t}})


def test_argv_folder_and_stdin(work):
    c = run(work)
    assert c["status"] == "OK", c
    log = runner_fakes.logged(work)
    assert log["argv"] == ["--model", MODEL, "--output-format", "stream-json", "--disable-slash-commands"]
    assert log["cwd"] == str((work / "work").resolve())
    assert log["stdin"].replace("\r\n", "\n") == PROMPT


def test_step_prices_the_counts_of_a_review_run_at_1_558(work):
    """The shipped prices: thinking is inside the output, the cache reads are priced apart."""
    c = run(work)
    assert (c["status"], c["last_line"]) == ("OK", "CODE-REVIEW: no findings")
    assert (c["input_tokens"], c["output_tokens"], c["cache_read_tokens"], c["cache_write_tokens"]) == (
        276797, 34232, 1425077, None)
    assert round(c["usd"], 3) == 1.558 and c["cli_seconds"] == 12.5
    assert (work / "run" / "reply.txt").read_text(encoding="utf-8") == "I read the diff.\n\nCODE-REVIEW: no findings"


def test_parse_the_stream_of_a_review_run():
    reply = antigravity.parse((FIX / "stream-726.jsonl").read_text(encoding="utf-8"), table())
    assert reply.tokens == {"input": 138627, "output": 29979, "cache_read": 404658, "cache_write": None}
    assert reply.calls == [{"model": MODEL, "in": 138627, "cr": 404658, "cw5": 0, "cw1": 0, "out": 29979}]
    assert reply.final_text == "<text 2131 chars>" and reply.failed is None and reply.unavailable is None
    assert reply.report.startswith("<text 26 chars><text 48 chars>")  # step 33, the only turn with text
    assert reply.cli_seconds == pytest.approx(254.717808852)


def test_with_no_result_the_text_and_the_usage_come_from_the_steps():
    text = (FIX / "stream-726.jsonl").read_text(encoding="utf-8")
    cut = "".join(x + "\n" for x in text.splitlines() if '"event": "result"' not in x)
    reply = antigravity.parse(cut, table())
    assert reply.tokens == {"input": 138627, "output": 29979, "cache_read": 404658, "cache_write": None}
    assert reply.final_text == reply.report and reply.final_text.endswith("<text 38 chars><text 1 chars>")
    assert reply.failed == "no result event"


def test_the_report_joins_each_turn_and_the_final_text_is_the_last_turn():
    first = json.dumps(ev(step_index=0, state="DONE", step_type="agent_response", text_delta="first")) + "\n"
    reply = antigravity.parse(first + stream(response=None), table())
    assert reply.report == "first\n\nI read the diff.\n\nCODE-REVIEW: no findings"
    assert reply.final_text == "I read the diff.\n\nCODE-REVIEW: no findings"


def test_a_result_status_other_than_success_is_failed_with_the_status_in_the_reason(work, monkeypatch):
    runner_fakes.output(monkeypatch, work, stream(status="ERROR"))
    c = run(work)
    assert (c["status"], c["reason"], c["exit_code"]) == ("FAILED", "the result status is ERROR", 0)
    assert round(c["usd"], 3) == 1.558  # the usage still counts


def test_exit_0_with_no_result_event_is_failed(work, monkeypatch):
    runner_fakes.output(monkeypatch, work, stream(result=False))
    c = run(work)
    assert (c["status"], c["reason"]) == ("FAILED", "no result event")


def test_a_non_zero_exit_with_an_allowed_last_line_is_failed(work, monkeypatch):
    monkeypatch.setenv("FAKE_CLI_EXIT", "1")
    c = run(work)
    assert (c["status"], c["reason"]) == ("FAILED", "agy exited with code 1")


def test_require_reads_with_no_read_file_is_unavailable(work, monkeypatch):
    runner_fakes.output(monkeypatch, work, stream(read=False))
    c = run(work)
    assert (c["status"], c["reason"]) == ("UNAVAILABLE", "no read_file ran")
    assert run(work, table())["status"] == "OK"  # without require_reads


def test_a_read_file_that_did_not_finish_does_not_count():
    text = stream().replace('"state": "DONE", "step_type": "tool"', '"state": "ERROR", "step_type": "tool"')
    assert antigravity.parse(text, table(require_reads=True)).unavailable == "no read_file ran"


@pytest.mark.parametrize("key,value", [("require_reads", "yes"), ("dangerously_skip_permissions", True),
                                       ("api_key", "k"), ("extra_args", ["-x"]), ("sandbox", "read-only"),
                                       ("model", "a b")])
def test_a_bad_table_is_a_usage_error(key, value):
    with pytest.raises(UsageError):
        antigravity.validate("neon", table(wrap=["/w/wrap-neon.sh", "read"], **{key: value}))


def test_a_table_with_no_wrap_is_a_usage_error(work):
    """agy has no stdin form of the prompt: without the wrap there is no -p, no hook and no sign-in home."""
    antigravity.validate("neon", table(wrap=["/w/wrap-neon.sh", "read"]))
    with pytest.raises(UsageError, match="needs a wrap"):
        antigravity.validate("neon", table())
    with pytest.raises(UsageError, match="needs a wrap"):
        run_step(work / "work", work / "prompt.md", 60, "neon", work / "run", cfg={"runners": {"neon": table()}})
    assert not (work / "cli-log.json").exists()  # agy did not start


def test_the_example_table_is_valid():
    from runner import config
    t = config.runner_config(config.load_workbench(ROOT / "config" / "workbench.example.toml"), "neon")
    adapters.get(t["adapter"]).validate("neon", t)
    assert (t["model"], t["require_reads"], t["wrap"][1]) == (MODEL, True, "read")
    assert t["wrap"][0].endswith("/scripts/wrap-neon.sh")


# The quota stop of a Neon step: a quota form in the result event, a tool output, stderr or the
# nested log makes the step FAILED, whatever its last line; quota_resets_at is the end time plus "Resets in".

import datetime as dt  # noqa: E402

QUOTA_568 = (FIX / "quota-568.txt").read_text(encoding="utf-8")
QUOTA = "RESOURCE_EXHAUSTED (code 429): Individual quota reached. Please upgrade. Resets in 1h54m39s."
# the CLI's own error line in a tool output; built from parts: no file line starts with it
AGY = "\n" + "AGY_" + 'ERROR: {"status":"RESOURCE_EXHAUSTED","error_code":429}'


def at(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def with_events(*events, **kw) -> str:
    """The synthetic OK stream with the events before its result."""
    lines = stream(**kw).splitlines(keepends=True)
    return "".join(lines[:-1]) + "".join(json.dumps(e) + "\n" for e in events) + lines[-1]


def tool_output(text: str) -> dict:
    return ev(step_index=5, state="DONE", step_type="tool", tool_name="run_command",
              tool_info={"name": "run_command", "parameters": {"CommandLine": "claude -p review"}, "output": text})


def test_the_validate_accepts_the_write_wrap():
    antigravity.validate("neon-build", table(wrap=["/w/wrap-neon.sh", "write"]))


def test_parse_the_568_write_stream_finds_the_nested_quota_stop():
    reply = antigravity.parse((FIX / "stream-568-write.jsonl").read_text(encoding="utf-8"), table())
    assert reply.quota.startswith("error: Individual quota reached.") and "Resets in 1h54m39s." in reply.quota
    assert reply.failed is None  # the result status of 568 is SUCCESS


def test_a_quota_form_in_a_tool_output_is_failed_whatever_the_last_line(work, monkeypatch):
    runner_fakes.output(monkeypatch, work, with_events(tool_output("Command exited with code 1.\n" + QUOTA + AGY)))
    c = run(work)
    assert (c["status"], c["reason"]) == ("FAILED", "quota stop: " + QUOTA)
    assert c["last_line"] == "CODE-REVIEW: no findings"
    assert at(c["quota_resets_at"]) == at(c["end"]) + dt.timedelta(hours=1, minutes=54, seconds=39)


def test_a_quota_form_in_the_result_event_is_failed(work, monkeypatch):
    text = stream(status="ERROR").replace('"status": "ERROR"', '"status": "ERROR", "error": "Resets in 5m. '
                                          'Individual quota reached"')
    runner_fakes.output(monkeypatch, work, text)
    c = run(work)
    assert (c["status"], c["reason"]) == ("FAILED", "quota stop: Resets in 5m. Individual quota reached")
    assert at(c["quota_resets_at"]) == at(c["end"]) + dt.timedelta(minutes=5)


def test_a_quota_form_on_stderr_is_failed(work, monkeypatch):
    monkeypatch.setenv("FAKE_CLI_STDERR", QUOTA_568)
    monkeypatch.setenv("FAKE_CLI_EXIT", "1")
    c = run(work)
    assert c["status"] == "FAILED" and c["reason"].startswith("quota stop: ") and "quota reached" in c["reason"]
    assert at(c["quota_resets_at"]) == at(c["end"]) + dt.timedelta(hours=1, minutes=54, seconds=39)


def test_a_nested_quota_line_is_failed_with_no_reset_time(work):
    home = work / "work.step" / "home"
    home.mkdir(parents=True)
    (home / ".wb-nested.jsonl").write_text(json.dumps({"time": "t", "seconds": 4, "exit": 1, "status": None,
                                                       "quota": True, "code_review": None}) + "\n", encoding="utf-8")
    c = run(work)
    assert (c["status"], c["reason"], c["quota_resets_at"]) == ("FAILED", "quota stop: a nested call hit its quota",
                                                                None)
    assert c["nested"] == {"calls": 1, "seconds": 4, "quota": 1, "failed": 1}


def test_a_quota_form_in_agent_text_or_tool_parameters_is_not_a_quota_stop(work, monkeypatch):
    say = ev(step_index=3, state="DONE", step_type="agent_response", text_delta="I grep for " + QUOTA + "\n")
    param = ev(step_index=4, state="DONE", step_type="tool", tool_name="run_command",
               tool_info={"name": "run_command", "parameters": {"CommandLine": "grep -rn '" + QUOTA + "' ."}})
    runner_fakes.output(monkeypatch, work, with_events(say, param, tool_output("no match")))
    c = run(work)
    assert (c["status"], c["quota_resets_at"]) == ("OK", None)
    assert antigravity.parse(with_events(say, param), table()).quota is None


def test_a_quota_stop_with_no_reset_time_gives_null():
    reply = antigravity.parse(with_events(tool_output("RESOURCE_EXHAUSTED (code 429)" + AGY)), table())
    assert reply.quota == "RESOURCE_EXHAUSTED (code 429)"


def test_a_quota_stop_wins_over_the_time_limit_and_the_reset_is_from_the_end(work, monkeypatch):
    runner_fakes.output(monkeypatch, work, with_events(tool_output(QUOTA + AGY), result=False))
    monkeypatch.setenv("FAKE_CLI_CHILD", str(work / "child.pid"))
    t = {"wrap": [(work / "wrap.txt").read_text(encoding="utf-8")], **table()}
    c = run_step(work / "work", work / "prompt.md", 1.0, "neon", work / "run", cfg={"runners": {"neon": t}})
    assert (c["status"], c["reason"]) == ("FAILED", "quota stop: " + QUOTA)
    delta = dt.timedelta(hours=1, minutes=54, seconds=39)
    assert at(c["quota_resets_at"]) == at(c["end"]) + delta != at(c["start"]) + delta


def test_a_quota_form_in_the_final_response_is_agent_text_not_a_quota_stop(work, monkeypatch):
    """Review finding: result.response is the agent's final text; it may quote the form."""
    response = "I checked the retry on RESOURCE_EXHAUSTED.\n\nCODE-REVIEW: no findings"
    runner_fakes.output(monkeypatch, work, stream(response=response))
    c = run(work)
    assert (c["status"], c["quota_resets_at"]) == ("OK", None)


# a tool output is a quota stop only with a line that starts "AGY_ERROR: " whose JSON has status
# RESOURCE_EXHAUSTED (the CLI's own error), so a grep or cat of a source that holds the form is no false stop.

GREP = ("runner/adapters/antigravity.py:47:QUOTA = re.compile(r\"RESOURCE_EXHAUSTED|Individual quota reached\")\n"
        "tests/fixtures/antigravity/quota-568.txt:1:" + QUOTA + "\n")


@pytest.mark.parametrize("text", [GREP, QUOTA, QUOTA + "\n" + "AGY_" + 'ERROR: {"status":"OTHER"}',
                                  QUOTA + "\n" + " x AGY_" + 'ERROR: {"status":"RESOURCE_EXHAUSTED"}',
                                  QUOTA + "\n" + "AGY_" + 'ERROR: {"error":{"status":"RESOURCE_EXHAUSTED"}}',
                                  QUOTA + "\n" + "AGY_" + "ERROR: RESOURCE_EXHAUSTED"],
                         ids=["grep", "free text", "other status", "not at the line start", "nested status", "no json"])
def test_a_quota_form_in_a_tool_output_with_no_agy_error_quota_line_is_no_quota_stop(text):
    assert antigravity.parse(with_events(tool_output(text)), table()).quota is None


def test_a_grep_of_a_source_with_the_form_leaves_the_step_ok(work, monkeypatch):
    runner_fakes.output(monkeypatch, work, with_events(tool_output(GREP)))
    c = run(work)
    assert (c["status"], c["quota_resets_at"]) == ("OK", None)


def test_the_agy_error_quota_line_gives_the_first_line_with_the_form_as_the_reason():
    text = "Command exited with code 1.\n" + QUOTA + AGY
    assert antigravity.parse(with_events(tool_output(text)), table()).quota == QUOTA


# an "AGY_ERROR: " line with JSON nested past the recursion limit is no quota stop, the same
# as any other line that is not JSON; it must not abort the step before the step writes its counters.
DEEP = "AGY_" + "ERROR: " + "[" * 100000 + "0" + "]" * 100000


def test_an_agy_error_line_nested_too_deep_is_no_quota_stop():
    assert antigravity.parse(with_events(tool_output(QUOTA + "\n" + DEEP)), table()).quota is None


def test_an_agy_error_line_nested_too_deep_leaves_the_step_ok(work, monkeypatch):
    runner_fakes.output(monkeypatch, work, with_events(tool_output(QUOTA + "\n" + DEEP)))
    c = run(work)
    assert (c["status"], c["quota_resets_at"]) == ("OK", None)
