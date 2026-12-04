"""the docs of the stage machine, its config keys, and the
standard library only."""

from __future__ import annotations

import ast
import re
import sys
import tomllib

import pytest

from conftest import ROOT

WB = ROOT / "wb"


def readme() -> str:
    return (WB / "README.md").read_text(encoding="utf-8")


def test_the_wb_readme_states_the_commands_transitions_and_stops():
    text = readme()
    for heading in ("## Commands", "## Transitions", "## Stops and the budget", "## The item folder"):
        assert f"\n{heading}\n" in text, heading
    for command in ("intake <spec> --id <id>", "run-next <id>", "answer <id> --file <file>", "hold <id>",
                    "approve <id> <merge|live|high> [--head <sha40> (merge and live only)]", "status [<id>] [--json]",
                    "pages --out <dir> [--answer-url <url>]", "pull-answers --queue <dir>",
                    "record <id> <pr|gate|merge|follow-up|by-hand> [options]",
                    "rework <id> --file <file> --by <main|owner>"):
        assert f"python -m wb {command}" in text, command
    for line in ("SPEC-CHECK <id>: GO", "SPEC-CHECK <id>: QUESTIONS - <n> questions", "BUILD: READY <sha>",
                 "BUILD: BLOCKED - <reason>", "REVIEW: CLOSE", "REVIEW: REWORK - <n> blocking", "REWORK: DONE",
                 "REWORK: BLOCKED - <reason>"):
        assert f"`{line}`" in text, line
    for case in range(1, 5):
        assert f"\n| {case} | " in text


def test_the_wb_readme_states_the_high_approval_of_the_spec():
    """the approve row, the Transitions text and the specs guide."""
    text = readme()
    row = next(line for line in text.splitlines() if line.startswith("| `approve` |"))
    for part in ("binds to the spec", "needs no work folder", "before or after the spec check",
                 "`Approve high of item <id> at spec <path> sha256 <sha256>. Type the item id: `",
                 "`{\"kind\": \"high\", \"spec_sha256\", \"spec_bytes\", \"time\"}`", "**The prefix rule.**",
                 "first `spec_bytes` bytes still have its `spec_sha256`, in the same repository", "`kept`",
                 "again after the owner types the id, under the lock on `answer.flock`",
                 "`a high approval binds to the spec: no --head`", "`a run is active: approve when it stops`",
                 "`the spec changed since intake: run wb intake again`", "the `url` of the repository of the item",
                 "`the item changed since the prompt: run wb approve again`"):
        assert part in row, part
    transitions = text.split("\n## Transitions\n")[1].split("\n## ")[0]
    assert "The owner approves it when the main session shows the spec, after `intake`" in transitions
    assert "(the prefix rule of `approve`)" in transitions
    assert "the `url` of the approval is the repository of the item; else the build waits (case 3)" in transitions
    specs = (ROOT / "docs" / "specs.md").read_text(encoding="utf-8")
    assert "a last `## Answers to the spec check` section" in specs


def test_the_wb_readme_names_the_run_lock_of_approve():
    """the approve row names both locks that approve holds to the save."""
    row = next(line for line in readme().splitlines() if line.startswith("| `approve` |"))
    assert "holds `answer.flock` and `run.flock` to the save" in row


def test_the_wb_readme_links_resolve():
    links = re.findall(r"\]\(([^)#\s]+)\)", readme())
    assert links
    for target in links:
        assert (WB / target).resolve().exists(), target


@pytest.mark.parametrize("name,link", [("README.md", "](wb/README.md)"),
                                       ("process/stages.md", "](../wb/README.md)"),
                                       ("process/runner-contract.md", "](../wb/README.md)")])
def test_the_docs_name_the_stage_machine(name, link):
    text = (ROOT / name).read_text(encoding="utf-8")
    assert "`python -m wb`" in text and link in text and "stage machine" in text


def test_the_new_config_keys_exist():
    with (ROOT / "config" / "workbench.example.toml").open("rb") as f:
        cfg = tomllib.load(f)
    assert cfg["state"]["home"] and cfg["work"]["home"]
    assert cfg["work"]["base"] == "main"
    assert cfg["tracker"]["kind"] == "local"
    assert cfg["steps"]["max_seconds"] > 0
    with (ROOT / "config" / "personas.example.toml").open("rb") as f:
        assert f.read().count(b"[roles.second-reviewer]") == 1


def _imports(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            yield node.module.split(".")[0]


@pytest.mark.parametrize("path", sorted(WB.rglob("*.py")), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_wb_uses_the_standard_library_only(path):
    for name in _imports(path):
        assert name in ("wb", "runner", "__future__") or name in sys.stdlib_module_names, name


def test_the_wb_readme_states_the_host_parts():
    """the guard, the push, the detached run and the interrupted step."""
    text = readme()
    for heading in ("## The push", "## The secret guard", "## The host"):
        assert f"\n{heading}\n" in text, heading
    for need in ("python -m wb run-next <id> [--foreground]", "`WB: STARTED <id> - log <path>`",
                 "`WB: RUN REFUSE <id> - a run is going (pid <n>)`", "**The interrupted step.**",
                 "`delivery.push_token_file`", "`guard`", "never the matched text", "Nothing starts at boot."):
        assert need in text, need


def test_the_example_config_has_the_push_token_file_and_the_guard():
    text = (ROOT / "config" / "workbench.example.toml").read_text(encoding="utf-8")
    with (ROOT / "config" / "workbench.example.toml").open("rb") as f:
        assert tomllib.load(f)["delivery"]["push_token_file"].startswith("/")
    assert "# guard = true" in text


def test_the_wb_readme_states_the_mcp_server():
    """the 4 tools, the install and no approve tool."""
    text = readme()
    assert "\n## The MCP server\n" in text
    for need in ("`wb_status`", "`wb_intake`", "`wb_answer`", "`wb_run_next`", "`wb_rework`", "`~/.local/bin/wb-mcp`",
                 "There is no approve tool", "`python -m wb.mcp`"):
        assert need in text, need


@pytest.mark.parametrize("doc", ["wb/README.md", "plugin/README.md"])
def test_the_docs_state_the_path_of_the_mcp_server(doc):
    """the script sets the PATH, the install is a link, and the fix for another host."""
    text = (ROOT / doc).read_text(encoding="utf-8")
    for need in ("puts `~/.local/bin` first on `PATH`", "a symbolic link to", "set `PATH` in the ssh command"):
        assert need in text, need


def test_the_wb_readme_states_the_reply_file():
    """the next step reads reply.txt, else stdout.txt."""
    assert "`reply.txt`" in readme()


def test_the_wb_readme_and_docstrings_state_the_guard_of_ignored_files():
    """the ignored files, the caches, the hidden change and info/exclude."""
    from wb import guard, machine

    sections = {h: readme().split(f"\n## {h}\n", 1)[1].split("\n## ", 1)[0] for h in ("The secret guard", "The push")}
    for pin in ("an ignored file,", "info/exclude", "__pycache__"):
        assert pin in sections["The secret guard"] and pin in guard.__doc__, pin
    assert "info/exclude" in sections["The push"] and "--skip-worktree" in sections["The push"]
    assert "read-tree HEAD" in machine.uncommitted.__doc__ and "--assume-unchanged" in machine.uncommitted.__doc__


def test_the_wb_readme_and_the_pull_docstring_state_the_answer_lock_and_the_name_rule():
    """answer.flock in the answer and pull-answers rows and the item folder, and 200 bytes."""
    from wb import pull

    rows = {c: next(line for line in readme().splitlines() if line.startswith(f"| `{c}` |"))
            for c in ("answer", "pull-answers")}
    folder = readme().split("\n## The item folder\n", 1)[1].split("\n## ", 1)[0]
    for text in (rows["answer"], rows["pull-answers"], folder, pull.__doc__):
        assert "answer.flock" in text, text[:60]
    for text in (rows["pull-answers"], pull.__doc__):
        assert "200 bytes" in text


def test_the_wb_readme_and_the_guard_docstring_state_the_junction_and_the_hunk_header():
    """a junction counts as a link; the hunk-header context is not scanned."""
    from wb import guard

    section = readme().split("\n## The secret guard\n", 1)[1].split("\n## ", 1)[0]
    for pin in ("junction", "hunk header"):
        assert pin in section and pin in guard.__doc__, pin


def test_the_wb_readme_states_the_refusal_with_no_pid_and_the_change_list():
    """the refusal with no pid, the removal of uncommitted.txt and the quoted form."""
    row = next(line for line in readme().splitlines() if line.startswith("| `run-next` |"))
    folder = readme().split("\n## The item folder\n", 1)[1].split("\n## ", 1)[0]
    push_ = readme().split("\n## The push\n", 1)[1].split("\n## ", 1)[0]
    assert "`WB: RUN REFUSE <id> - a run is going` when" in row
    assert "`uncommitted.txt`, the paths of the last wait" in folder and "no such change removes it" in folder
    assert "`uncommitted.txt` in the item folder" in push_ and "finds no change removes the file" in push_
    assert "`json.dumps(path, ensure_ascii=False)`" in push_ and "1 line for each path" in push_


def test_the_example_config_readme_and_docstring_state_notify():
    """the example [notify] table; the command, the kinds and the keys in the docs."""
    from wb import cli

    with (ROOT / "config" / "workbench.example.toml").open("rb") as f:
        assert tomllib.load(f)["notify"] == {"command": [], "page_url": "", "quiet": "22:00-06:30",
                                             "digests": ["07:00", "19:00"], "fyi_minutes": 30, "remind_hours": 4}
    row = next(line for line in readme().splitlines() if line.startswith("| `notify` |"))
    config = readme().split("\n## Config\n", 1)[1].split("\n## ", 1)[0]
    assert "python -m wb notify" in readme() and "python -m wb notify" in cli.__doc__
    for kind in ("wait", "step_failed", "budget_alert", "ready", "build", "intake", "merge"):
        assert f"`{kind}`" in row and kind in cli.__doc__, kind
    for key in ("case", "text", "key", "role", "status", "reason", "limit", "tier", "sha", "by"):
        assert f"`{key}`" in row, key
    for key in ("command", "page_url", "quiet", "digests", "fyi_minutes", "remind_hours"):
        assert f"`notify.{key}`" in config and f"notify.{key}" in cli.__doc__, key
    for need in ("`events.jsonl`", "`notify-state.json`", "`notify.flock`", '`{"title", "body", "priority", "tags", '
                 '"click"}`', "`WB: NOTIFY sent=<n> held=<n> skipped=<n>`", "`WB: NOTIFY BUSY`",
                 "`WB: NOTIFY FAIL <reason>`", "`Merged but not live: not known`", "with no shell"):
        assert need in row, need


def test_the_example_config_readme_and_docstring_state_pester():
    """the example [pester] table, off; the pester row, the pull-answers and pages rows."""
    from wb import cli

    with (ROOT / "config" / "workbench.example.toml").open("rb") as f:
        assert tomllib.load(f)["pester"] == {"enabled": False, "quiet": "23:00-06:00"}
    rows = {name: next(line for line in readme().splitlines() if line.startswith(f"| `{name}` |"))
            for name in ("pester", "pull-answers", "pages", "notify")}
    config = readme().split("\n## Config\n", 1)[1].split("\n## ", 1)[0]
    assert "python -m wb pester" in readme() and "python -m wb pester" in cli.__doc__
    for key in ("enabled", "quiet"):
        assert f"`pester.{key}`" in config and f"pester.{key}" in cli.__doc__, key
    for need in ("`pester.flock`", "`pester-state.json`", "`pester-log.jsonl`", "`WB: PESTER sent=<n> held=<n>`",
                 "`WB: PESTER OFF`", "`WB: PESTER BUSY`", "`WB: PESTER FAIL <reason>`", "`Workbench: <n> waiting`",
                 "`Workbench pile-up: <n> waiting`", "`Workbench pile-up cleared`", "`quiet_minutes(conf, start, end)`",
                 "`default`", "`high`", "`max`", "`Build after:`"):
        assert need in rows["pester"], need
    for need in ("`S`, `K` or `T`", "`snooze`, `ack` or `talk`", '`events.key("ready", id)`'):
        assert need in rows["pull-answers"], need
    assert "`waits.html`" in rows["pages"] and "`S` (Snooze 1 h) or `K` (Ack)" in rows["pages"]
    assert "`snooze`, `ack` and `talk` (`ref`)" in rows["notify"] and "`pester.enabled` true" in rows["notify"]
    for kind in ("snooze", "ack", "talk"):
        assert kind in cli.__doc__, kind


def test_the_wb_readme_states_wb_call():
    """the 2 commands, the 2 cron lines, each key of the env file and the contract URL."""
    from wb import call, cli

    with (ROOT / "config" / "workbench.example.toml").open("rb") as f:
        assert tomllib.load(f)["call"] == {"env_file": "~/.config/wb-call.env"}
    text = readme()
    row = next(line for line in text.splitlines() if line.startswith("| `call` |"))
    config = text.split("\n## Config\n", 1)[1].split("\n## ", 1)[0]
    env_file = row.split("**The env file.**", 1)[1].split("**Cron.**", 1)[0]
    for command in ("python -m wb call check", "python -m wb call tick"):
        assert f"\n{command}\n" in text and command in cli.__doc__, command
    for need in ("`5 6 * * * python -m wb call check`", "`1-59/5 * * * * python -m wb call tick`",
                 "`<WB_VOICE_PUBLIC_BASE>/wb-voice/twilio/gather?w=<id>.<ref>[,<id>.<ref>...]`", "`&talk=1`",
                 "`call-state.json`", "`call.flock`", "mode 600", f"`{call.MENU}`", "`WB: CALL on`", "`WB: CALL off`",
                 "`WB: CALL calls=<n>`", "`WB: CALL BUSY`", "`WB: CALL FAIL <reason>`"):
        assert need in row, need
    for key in ("TWILIO_ACCOUNT_SID", "TWILIO_API_KEY_SID", "TWILIO_API_KEY_SECRET", "WB_CALL_FROM", "WB_CALL_TO",
                "WB_CALL_MODE", "WB_VOICE_PUBLIC_BASE", "WB_CALL_TALK", "WB_CALL_SAY_MENU"):
        assert f"`{key}`" in env_file, key
    assert "`call.env_file`" in config and "call.env_file" in cli.__doc__


def test_the_wb_readme_states_wb_call_voice():
    row = next(line for line in readme().splitlines() if line.startswith("| `call` |"))
    env_file = row.split("**The env file.**", 1)[1].split("**Cron.**", 1)[0]
    assert "`WB_CALL_VOICE`" in env_file
    assert "`Google.en-US-Chirp3-HD-Aoede`" in env_file
    assert "unset uses the Twilio default voice" in env_file

    text = (ROOT / "config" / "workbench.example.toml").read_text(encoding="utf-8")
    table = text.split("\n[call]\n", 1)[1].split("\n[", 1)[0]
    assert "# WB_CALL_VOICE=Google.en-US-Chirp3-HD-Aoede" in table.splitlines()
    assert tomllib.loads(text)["call"] == {"env_file": "~/.config/wb-call.env"}


def test_the_deliver_keys_exist():
    """the keys of wb deliver, with no host, and their docs."""
    with (ROOT / "config" / "workbench.example.toml").open("rb") as f:
        table = tomllib.load(f)["deliver"]
    assert (table["retry_seconds"], table["slot_seconds"], table["command_seconds"]) == (300, 14400, 7200)
    assert table["review_state"] == "In Review" and table["gate_source"] == [] and table["ado"] == []
    assert table["default"] == {"host_test": [], "code_review": [], "second_review": []}
    text = readme()
    assert "python -m wb deliver <id> [--foreground]" in text and text.count("\n| `deliver` | ") == 1
    config = text.split("\n## Config\n", 1)[1].split("\n## ", 1)[0]
    for key in ("retry_seconds", "slot_seconds", "command_seconds", "review_state", "gate_source", "ado"):
        assert f"`deliver.{key}`" in config, key
    for key in ("host_test", "code_review", "second_review", "[deliver.default]", "[deliver.<repos name>]"):
        assert f"`{key}`" in config, key


def test_the_docs_state_wb_rework():
    """the row, the transition and the tool of wb rework, and 5 commands and 5 tools."""
    from wb import cli, mcp

    row = next(line for line in readme().splitlines() if line.startswith("| `rework` |"))
    for need in ("answer.flock", "run.lock", "65536 bytes", "`records.reworks`", "stage `rework`, status `running`",
                 "`WB: REWORK OK <id> round <n>`", "`WB: REWORK REFUSE <id> - <reason>`"):
        assert need in row, need
    assert "\n| delivery/ready | `wb rework <id>` (no step) | rework, status running" in readme()
    assert "\n| `wb_rework` | `id`, `answer` | `wb rework <id> --by main`" in readme()
    assert "python -m wb rework <id> --file <file> --by <main|owner>" in cli.__doc__
    assert "6 tools" in mcp.__doc__ and "wb_rework" in mcp.__doc__
    root = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "6 slash commands (`intake`, `status`, `answer`, `rework`, `run-next`, `wait`)" in root
    assert "4 slash commands" not in root
    plugin = (ROOT / "plugin" / "README.md").read_text(encoding="utf-8")
    assert "6 slash commands over" in plugin and "all 6 commands" in plugin


# the usage block

def test_the_wb_readme_states_usage():
    text = readme()
    assert "\n## Usage and quota\n" in text
    section = text.split("\n## Usage and quota\n")[1].split("\n## ")[0]
    for part in ("`usage:`", "`usage/samples.jsonl`", "`rate_limit_event`", "`~/.codex/sessions/**/*.jsonl`",
                 '`~/.local/bin/agy -p "/usage" --output-format json`', "`usage.antigravity_home`",
                 "`~/.config/workbench/antigravity-home`", "`claude-token`", "`review-token`", "60 minutes",
                 "20 seconds", "`1,234`", "`12,345.7`", "`41.0%`", "`0.04` is `0.0`",
                 "`wb status <id> --json` keeps the raw values",
                 "`time`, `group`, `credential`, `window`, `used_percent`, `resets_at`, `source`, `error`",
                 "`item`, `step` and `adapter`", "100.0%", "A window whose reset time has passed",
                 "7 and 30 days", "`run-next` never sends a probe"):
        assert part in section, part
    assert "the id `usage` is the folder of the usage samples: a usage error before the spec is read" in text


def test_the_docs_state_the_third_review():
    """the switch, the command, the role and the rule that its findings are Bugs."""
    text = readme()
    assert "python -m wb third-review <id> --head <sha40>" in text and "| `third-review` |" in text
    assert "`review.third_reviewer`" in text.split("\n## Config\n", 1)[1].split("\n## ", 1)[0]  # the key list
    stages = (ROOT / "process" / "stages.md").read_text(encoding="utf-8")
    assert "`role:third-reviewer`" in stages and "`config:review.third_reviewer`" in stages
    assert "never a rework round" in stages.lower() and "as a Bug" in stages
    assert (ROOT / "roles" / "third-reviewer.md").is_file()
    with (ROOT / "config" / "workbench.example.toml").open("rb") as f:
        assert tomllib.load(f)["review"]["third_reviewer"] is False
    with (ROOT / "config" / "personas.example.toml").open("rb") as f:
        assert tomllib.load(f)["roles"]["third-reviewer"] == {"persona": "lisa", "runner": "neon"}


def test_the_docs_state_record_by_hand():
    """the record row names by-hand and its 3 refusals."""
    row = next(line for line in readme().splitlines() if line.startswith("| `record` |"))
    for need in ("`by-hand --note", "`records.by_hand`", "no `merge` record", "running", "High", "exit 2",
                 "`closed_by_hand`", "`wb deliver` refuses"):
        assert need in row, need


def test_the_third_review_row_names_openai_key_and_1_pattern_file():
    """the guard of the third review reads scripts/patterns.txt only and stops openai-key."""
    text = readme()
    row = next(line for line in text.splitlines() if line.startswith("| `third-review` |"))
    assert "`openai-key`" in row and "`scripts/patterns.txt`" in row
    assert "patterns-google.txt" not in text


def test_the_docs_state_the_builder_choice_and_the_ready_rule():
    """The checks of AC 7."""
    text = readme()
    assert "**The builder choice.**" in text
    for phrase in ("`option_runner`", "`option_tiers`", "fewer than 3 open builds", "`builder_fallback`",
                   "`quota-<runner>.json`", "its end plus 2 hours", "`built by: <runner>`",
                   "`fallback: step <n> on <runner>: <reason>`", "`quota stop: <runner> until <local time>`",
                   "the card `Builders`", "the item keeps its 1 retry"):
        assert phrase in text, phrase
    stages = (ROOT / "process" / "stages.md").read_text(encoding="utf-8")
    stage3 = stages.split("### Stage 3: the builder's self-check")[1].split("\n### ")[0]
    assert "**The READY rule.**" in stage3
    for phrase in ("`SELF-CHECK: <k> of <n> mutants killed, <s> survived, by builder` with k + s = n",
                   "`SELF-CHECK: no mutants, by builder: <reason>`", "exited 0", "the head of the work folder",
                   "falls back to the role map"):
        assert phrase in stage3, phrase


def test_the_docs_state_the_codex_builder_trial():
    """the order, the cap, the stop, the load rule and 1 trial per item."""
    text = readme()
    part = text.split("**The Codex builder trial.**")[1].split("\n")[0]
    for phrase in ("`low_runner`", "`low_runner_items`", "a whole number of 1 to 100", "**The order.**",
                   "of any size", "before the other choices of the builder choice", "adapter `codex`",
                   "quota stop", "the second reviewer too", "**The cap and the stop.**", "`full`", "`stopped`",
                   "4 or more rework rounds", "over the Codex trial items alone", "the load rule",
                   "at most 1 open build", "`trial.flock`", "**1 trial per item.**", "first build, done or open",
                   "stays one after a fallback", "no item counts in 2 trials", "the card `Low builder trial`",
                   "`Fallbacks: <n>`", "a fallback is no first pass"):
        assert phrase in part, phrase


def test_the_docs_state_the_clone_uses_the_push_token():
    """wb/push.py docstring and wb/README.md say where the push token goes."""
    from wb import push

    doc = push.__doc__
    assert doc
    for phrase in ("push", "ls-remote", "clone"):
        assert phrase in doc, phrase
    text = readme()
    folder = text.split("\n## The item folder\n", 1)[1].split("\n## ", 1)[0]
    assert "over https with the push token" in folder
    assert "must be able to read each repository that the runner builds" in folder
    push_section = text.split("\n## The push\n", 1)[1].split("\n## ", 1)[0]
    for phrase in ("push", "ls-remote", "clone"):
        assert phrase in push_section, phrase


def test_the_wb_readme_states_low_tier_second_review_when_spec_asks():
    """the tier table and deliver row say Low runs the second review when Checks ask."""
    text = readme()
    row = next(line for line in text.splitlines() if "`second-reviewer`" in line and line.startswith("| review"))
    assert "Low" in row and "Checks ask" in row
    deliver_row = next(line for line in text.splitlines() if line.startswith("| `deliver` |"))
    assert "Low tier when the spec's Checks ask" in deliver_row


def test_the_wb_readme_states_tier_runners():
    """the README paragraph next to The builder trial states tier_runners, the roles, the
    fallback to runner, and that third-review and review-pr keep their own runner."""
    text = readme()
    block = text.split("**The builder trial.**", 1)[1].split("\n## Transitions\n", 1)[0]
    assert "**Per-tier runners.**" in block
    part = block.split("**Per-tier runners.**", 1)[1].split("\n")[0]
    for phrase in ("`tier_runners`", "`[roles.builder]`", "`Low`", "`Medium`", "`High`", "falls back to `runner`",
                   "usage error at load", "`third-review`", "`review-pr`"):
        assert phrase in part, phrase


def test_the_docs_state_the_live_steps_line_and_the_done_due_rule():
    """the template has the Live steps line; the record row states the rule, the field and the
    DONE line."""
    specs = (ROOT / "docs" / "specs.md").read_text(encoding="utf-8")
    template = specs[specs.index("```markdown"):specs.index("## Rules")]
    header = template[:template.index("## Story")]
    assert "**Live steps:** <none, or the live steps>" in header
    assert "an old spec with no `**Live steps:**` line counts as unknown" in specs
    row = next(line for line in readme().splitlines() if line.startswith("| `record` |"))
    for words in ("`records.merge.done`", "`DONE: due ADO #<id>`", "`DONE: owner (<reason>)`", "Low or Medium",
                  "`**Live steps:** none`", "no open live step", "a plain number",
                  "`NOTE: item <id> was Done-due; set ADO back to the owner`"):
        assert words in row, words
    for reason in ("High tier", "live steps in the spec", "no Live steps line", "an open live step", "a part id",
                   "the spec is gone"):
        assert f"`{reason}`" in row, reason


def test_the_docs_state_the_step_answer_rework_and_defect_events():
    """the README, wb/events.py docstring and cli.__doc__ list the 5 new kinds and fields."""
    from wb import cli, events

    text = readme()
    rows = {name: next(line for line in text.splitlines() if line.startswith(f"| `{name}` |"))
            for name in ("notify", "answer", "rework", "record")}
    for cmd in ("python -m wb answer <id> --file <file> [--by <main|owner>]",
                "python -m wb record <id> defect --source <id> --note <text>"):
        assert cmd in text and cmd in cli.__doc__, cmd
    for kind in ("step_start", "step_end", "answer", "rework", "escaped_defect"):
        assert f"`{kind}`" in rows["notify"] and kind in events.__doc__ and kind in cli.__doc__, kind
    for field in ("step", "stage", "role", "runner", "status", "seconds", "usd", "INTERRUPTED",
                  "by", "case", "key", "minutes", "round", "source", "note"):
        assert f"`{field}`" in rows["notify"] and field in events.__doc__, field
    for writer in ("wb answer", "wb rework", "wb pull-answers"):
        assert writer in events.__doc__, writer
    assert "--by" in rows["answer"]
    assert "`rework`" in rows["rework"] and "`round`" in rows["rework"]
    for need in ("`defect --source", "`records.defects`", "`escaped_defect`", "merge record"):
        assert need in rows["record"], need


def test_the_wb_readme_states_wb_call_say_intro():
    row = next(line for line in readme().splitlines() if line.startswith("| `call` |"))
    env_file = row.split("**The env file.**", 1)[1].split("**The test call.**", 1)[0]
    for need in ("`WB_CALL_SAY_INTRO`", "`{count}`", "`{waits}`", "`{age}`", "`{items}`",
                 "`{count} {waits}, the oldest {age}. Items {items}.`"):
        assert need in env_file, need


def test_the_docs_state_call_answer_pause_seconds():
    """the call row, the Config key list and the commented example key."""
    text = readme()
    row = next(line for line in text.splitlines() if line.startswith("| `call` |"))
    for need in ("`call.answer_pause_seconds`", "0 to 5", "default 1", "0 gives no `Pause`",
                 '`<Pause length="N"/>`', "before the `Gather`", "both `call tick` and `call test`"):
        assert need in row, need
    config = text.split("\n## Config\n", 1)[1].split("\n## ", 1)[0]
    assert "`call.answer_pause_seconds`" in config
    example = (ROOT / "config" / "workbench.example.toml").read_text(encoding="utf-8")
    table = example.split("\n[call]\n", 1)[1].split("\n[", 1)[0]
    assert "# answer_pause_seconds = 1" in table.splitlines()
    assert tomllib.loads(example)["call"] == {"env_file": "~/.config/wb-call.env"}


def test_the_docs_state_wb_wait():
    """wb/README.md, wb_wait row, [wait] config block and cli.__doc__."""
    from wb import cli

    text = readme()
    cmd = "python -m wb wait <id> [<id> ...] [--timeout SECONDS]"
    assert cmd in text and cmd in cli.__doc__
    row = next(line for line in text.splitlines() if line.startswith("| `wait` |"))
    for need in (
        "state",
        "closed",
        "event:<kind>",
        "`wait.default_seconds`",
        "`wait.max_seconds`",
        "`wait.mcp_max_seconds`",
        "`wait.poll_seconds`",
        r"WAIT: <status line> was=<stage>/<status> cause=<state\|closed\|event:<kind>>",
        "WAIT: TIMEOUT <ids> after <n> s",
    ):
        assert need in row, need
    mcp_row = (
        "| `wb_wait` | `ids`, optional `seconds` |"
        " `wb wait <ids> --timeout <seconds>`; at most `wait.mcp_max_seconds`; a time limit is not an error |"
    )
    assert f"\n{mcp_row}\n" in text
    config = text.split("\n## Config\n", 1)[1].split("\n## ", 1)[0]
    for key in ("default_seconds", "max_seconds", "mcp_max_seconds", "poll_seconds"):
        assert f"`wait.{key}`" in config, key
    example = (ROOT / "config" / "workbench.example.toml").read_text(encoding="utf-8")
    table = example.split("\n[wait]\n", 1)[1].split("\n[", 1)[0].splitlines()
    for line in (
        "# python -m wb wait: the time limits and the poll, in seconds.",
        "# default_seconds = 540",
        "# max_seconds = 3600",
        "# mcp_max_seconds = 540",
        "# poll_seconds = 2",
    ):
        assert line in table, line
    assert tomllib.loads(example)["wait"] == {}

