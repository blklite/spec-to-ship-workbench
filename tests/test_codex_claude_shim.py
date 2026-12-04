"""scripts/codex-claude-shim.py, `claude` in the write mode of the Codex wrap: a self-review runs
Codex read-only. A fake codex records its argv, env and stdin and prints what the test gives it; it never calls a
real codex."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid

import pytest

from conftest import ROOT

SHIM = ROOT / "scripts" / "codex-claude-shim.py"
MODEL = "gpt-6.1-sol"
# a literal list: a test that read the shim's list would weaken with it
FEATURES = ["apps", "plugins", "remote_plugin", "browser_use", "browser_use_external", "browser_use_full_cdp_access",
            "browser_annotation_api", "computer_use", "in_app_browser", "image_generation", "view_image",
            "multi_agent", "tool_suggest", "skill_mcp_dependency_install", "skill_search", "hooks", "goals",
            "realtime_conversation", "daemon_auto_start", "in_app_chat", "in_app_dictation",
            "in_app_local_automation", "in_app_updates", "in_app_voice", "plugin_sharing", "workspace_dependencies"]
FAKE_CODEX = """#!{py}
import json, os, sys
stdin = sys.stdin.read()
with open(os.environ["FAKE_CODEX_LOG"], "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ), "stdin": stdin, "cwd": os.getcwd()}}) + "\\n")
sys.stdout.write(os.environ.get("FAKE_CODEX_OUT", ""))
sys.stderr.write(os.environ.get("FAKE_CODEX_ERR", ""))
sys.exit(int(os.environ.get("FAKE_CODEX_EXIT", "0")))
"""


def events(*messages, failed=False) -> str:
    lines = [{"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"}]
    lines += [{"type": "item.completed", "item": {"id": f"i{n}", "type": "agent_message", "text": m}}
              for n, m in enumerate(messages)]
    lines.append({"type": "turn.failed", "error": {"message": "boom"}} if failed else
                 {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}})
    return "".join(json.dumps(x) + "\n" for x in lines)


@pytest.fixture
def box(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    codex = tmp_path / "pkg" / "codex"
    codex.parent.mkdir()
    codex.write_text(FAKE_CODEX.format(py=sys.executable), encoding="utf-8")
    codex.chmod(0o755)
    token = "sk-" + "ant-oat01-" + uuid.uuid4().hex
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "WB_CODEX_CLI": str(codex), "WB_CODEX_MODEL": MODEL,
           "CLAUDE_CODE_OAUTH_TOKEN": token, "FAKE_CODEX_LOG": str(tmp_path / "codex.jsonl"),
           "FAKE_CODEX_OUT": events("A first look.", "I read the diff.\n\nCODE-REVIEW: no findings")}
    return {"home": home, "work": work, "env": env, "token": token, "log": tmp_path / "codex.jsonl"}


def shim(b, *args, stdin=""):
    return subprocess.run([sys.executable, "-I", str(SHIM), *args], env=b["env"], input=stdin, capture_output=True,
                          text=True, cwd=b["work"])


def calls(b) -> list[dict]:
    return [json.loads(x) for x in b["log"].read_text(encoding="utf-8").splitlines()]


def nested(b) -> list[dict]:
    return [json.loads(x) for x in (b["home"] / ".wb-nested.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("args,stdin", [(("-p", "review it"), ""),
                                        (("-p", "--output-format", "json", "--model", "opus", "review it"), ""),
                                        (("--print", "--allowedTools", "Read", "review it"), ""),
                                        (("-p", "--output-format", "json"), "review it")])
def test_the_shim_runs_codex_read_only_with_the_exact_argv(box, args, stdin):
    r = shim(box, *args, stdin=stdin)
    assert r.returncode == 0, r.stderr
    [c] = calls(box)
    disable = [x for f in FEATURES for x in ("--disable", f)]
    assert c["argv"] == ["exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                         "-s", "read-only", "-c", 'web_search="disabled"', *disable,
                         "-m", MODEL, "-C", str(box["work"]), "-"]
    assert c["stdin"] == "review it"
    assert not any("dangerously" in a for a in c["argv"])


def test_the_shim_drops_the_claude_token(box):
    assert shim(box, "-p", "x").returncode == 0
    env = calls(box)[0]["env"]
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and box["token"] not in json.dumps(env)
    assert env["HOME"] == str(box["home"])


def test_the_shim_prints_a_claude_like_result_and_1_nested_line(box):
    r = shim(box, "-p", "x")
    res = json.loads(r.stdout)
    assert set(res) == {"type", "subtype", "is_error", "result", "duration_ms"}
    assert (res["type"], res["subtype"], res["is_error"]) == ("result", "success", False)
    assert res["result"] == "I read the diff.\n\nCODE-REVIEW: no findings"  # the last agent message
    [line] = nested(box)
    assert set(line) == {"time", "seconds", "exit", "status", "quota", "code_review"}
    assert (line["exit"], line["status"], line["quota"], line["code_review"]) == (
        0, None, False, "CODE-REVIEW: no findings")
    assert line["time"].endswith("Z")


def test_exit_1_still_writes_1_nested_line_and_an_error_result(box):
    box["env"].update(FAKE_CODEX_EXIT="1", FAKE_CODEX_OUT=events("CODE-REVIEW: 1 High", failed=True))
    r = shim(box, "-p", "x")
    assert r.returncode == 1
    res = json.loads(r.stdout)
    assert (res["subtype"], res["is_error"], res["result"]) == ("error_during_execution", True, "CODE-REVIEW: 1 High")
    [line] = nested(box)
    assert (line["exit"], line["quota"], line["code_review"]) == (1, False, "CODE-REVIEW: 1 High")


def test_no_agent_message_gives_stderr_as_an_error(box):
    box["env"].update(FAKE_CODEX_OUT="", FAKE_CODEX_ERR="not signed in\n")
    r = shim(box, "-p", "x")
    res = json.loads(r.stdout)
    assert (res["is_error"], res["result"], r.returncode) == (True, "not signed in", 1)
    assert nested(box)[0]["code_review"] is None


def test_a_failed_turn_with_exit_0_is_an_error(box):
    box["env"].update(FAKE_CODEX_OUT=events("half", failed=True))
    r = shim(box, "-p", "x")
    assert r.returncode == 1 and json.loads(r.stdout)["is_error"] is True
    # second review (Medium): the nested line logs the same effective exit, so the counter sees it
    [line] = nested(box)
    assert line["exit"] == 1


def test_no_cli_is_exit_127_with_a_nested_line(box, tmp_path):
    box["env"]["WB_CODEX_CLI"] = str(tmp_path / "none")
    r = shim(box, "-p", "x")
    assert r.returncode == 127 and "does not start" in json.loads(r.stdout)["result"]
    assert nested(box)[0]["exit"] == 127


def test_each_call_appends_a_line(box):
    shim(box, "-p", "x")
    shim(box, "-p", "y")
    assert len(nested(box)) == 2


def test_the_last_of_2_code_review_lines_is_the_one_logged(box):
    """Review (Low, mutant S12): with 2 CODE-REVIEW: lines in the final message, the nested line
    holds the last one, as the runner reads the last line of a reply."""
    box["env"]["FAKE_CODEX_OUT"] = events("Notes.\nCODE-REVIEW: draft\nMore notes.\n\nCODE-REVIEW: 2 Low")
    r = shim(box, "-p", "x")
    assert r.returncode == 0, r.stderr
    assert nested(box)[0]["code_review"] == "CODE-REVIEW: 2 Low"


def test_the_features_of_the_ruling_come_last_and_no_code_mode_host(box):
    """the 8 names of the ruling, after the names of the base, in the order of the ruling."""
    assert FEATURES[-8:] == ["daemon_auto_start", "in_app_chat", "in_app_dictation", "in_app_local_automation",
                             "in_app_updates", "in_app_voice", "plugin_sharing", "workspace_dependencies"]
    assert shim(box, "-p", "x").returncode == 0
    [c] = calls(box)
    assert "code_mode_host" not in c["argv"]
    assert [c["argv"][i + 1] for i, x in enumerate(c["argv"]) if x == "--disable"] == FEATURES
