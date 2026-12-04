"""The Antigravity adapter: `agy` in print mode, in its wrap: read-only (a review) or write (a build).

Runner table:

    adapter = "antigravity"
    model = "<model>"                   --model
    require_reads = true                optional: a run with no read_file is
                                        UNAVAILABLE (see parse)
    wrap = [".../scripts/wrap-neon.sh", "read"]     or "write" for a build

agy has no stdin form of the prompt: the wrap reads the prompt on stdin and
adds `-p <prompt>` and --dangerously-skip-permissions after the CLI, and its
hook allows only the read tools (scripts/wrap-neon.sh, scripts/neon-hook.py).
So the command line of the adapter holds neither, and the last guard of the
step still refuses "dangerously" in each argument.

The stream (--output-format stream-json) has 1 JSON object on each line, keyed
by "event": init, step_update (the text deltas of each turn, the state of each
tool) and result (status, response, usage).

A quota form (QUOTA) in the result event (not its response), on stderr or a
nested line with quota true (the log of the claude shim of write mode) is a
quota stop: the step is FAILED whatever the last line says. A tool's output is
one only with the CLI's own error line (tool_quota): a grep or cat of a source
may print the form. Agent text and tool parameters do not count: they may quote
the form. After each wrapped step the
step deletes the SIGN_IN_DIRS of the step home and copies the NESTED_LOG.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from runner import UsageError
from runner.adapters import Reply, check_keys, check_value, count

KEYS = {"require_reads"}
FORBIDDEN_KEYS = {
    "dangerously_skip_permissions": "the wrap adds the flag, and its hook is the gate",
    "api_key": "the CLI signs in with the sign-in of its wrap only",
    "extra_args": "no argument is passed through",
}
# a non-zero exit is FAILED, whatever the last line says
EXIT_FAILS = True
# the folders of the 2 sign-in copies in the step home, and the nested log of the claude shim there
SIGN_IN_DIRS = (".gemini/antigravity-cli", ".config/antigravity")
NESTED_LOG = ".wb-nested.jsonl"
QUOTA = re.compile(r"RESOURCE_EXHAUSTED|Individual quota reached")
AGY_ERROR = "AGY_ERROR: "  # the start of the CLI's own error line in a tool output


def quota_line(text) -> str | None:
    """The first line of text that holds a quota form, stripped, at most 300 characters."""
    if not isinstance(text, str) or not QUOTA.search(text):
        return None
    return next(x.strip()[:300] for x in text.splitlines() if QUOTA.search(x))


def tool_quota(text) -> str | None:
    """quota_line of a tool output that has a line "AGY_ERROR: <JSON>" with status RESOURCE_EXHAUSTED, else None."""
    for x in text.splitlines() if isinstance(text, str) else ():
        if x.startswith(AGY_ERROR):
            try:
                v = json.loads(x[len(AGY_ERROR):])
            except (ValueError, RecursionError):  # RecursionError: JSON nested too deep; not JSON, no quota stop
                continue
            if isinstance(v, dict) and v.get("status") == "RESOURCE_EXHAUSTED":
                return quota_line(text)
    return None


def _strings(v):
    if isinstance(v, dict):
        v = list(v.values())
    if isinstance(v, list):
        return [s for x in v for s in _strings(x)]
    return [v] if isinstance(v, str) else []


def check_quota(reply: Reply, stderr: str, nested: list) -> None:
    """After parse: a quota stop on stderr or in a nested line, when the stream had none."""
    reply.quota = reply.quota or quota_line(stderr) or (
        "a nested call hit its quota" if any(x.get("quota") is True for x in nested) else None)


def validate(name: str, table: dict) -> None:
    check_keys(name, table, KEYS, FORBIDDEN_KEYS)
    check_value(name, "model", table["model"])
    if not isinstance(table.get("require_reads", False), bool):
        raise UsageError(f"runner {name}: require_reads must be true or false")
    if not table.get("wrap"):  # check_wrap checks its form
        raise UsageError(f"runner {name}: the antigravity adapter needs a wrap (scripts/wrap-neon.sh read or write):"
                         " it gives the prompt, the hook and the sign-in home")


def program(table: dict) -> str:
    return "agy"


def argv(table: dict, exe: str, folder: Path) -> list[str]:
    return [exe, "--model", table["model"], "--output-format", "stream-json", "--disable-slash-commands"]


def parse(stdout: str, table: dict) -> Reply:
    turns: dict = {}  # the text of each agent_response step, by step_index
    step_usage = []  # the usage of each finished step
    reads = 0
    result = None
    quota = None
    for line in stdout.split("\n"):  # not splitlines: a JSON string may hold U+2028 as it is
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("event") == "result" and isinstance(ev.get("result"), dict):
            result = ev["result"]
            # not the response: that is agent text
            fields = {k: v for k, v in result.items() if k != "response"}
            quota = quota or next(filter(None, map(quota_line, _strings(fields))), None)
            continue
        step = ev.get("step_update")
        if ev.get("event") != "step_update" or not isinstance(step, dict):
            continue
        info = step.get("tool_info")
        if isinstance(info, dict):
            quota = quota or tool_quota(info.get("output"))
        if step.get("step_type") == "agent_response" and isinstance(step.get("text_delta"), str):
            turns[step.get("step_index")] = turns.get(step.get("step_index"), "") + step["text_delta"]
        if step.get("state") == "DONE":
            if isinstance(step.get("usage"), dict):
                step_usage.append(step["usage"])
            # a call the hook denied may still count: the stream shows no denied call
            if step.get("step_type") == "tool" and step.get("tool_name") == "read_file":
                reads += 1
    texts = [t for t in turns.values() if t]
    reply = Reply(report="\n\n".join(texts), quota=quota)
    response = result.get("response") if result else None
    reply.final_text = response if isinstance(response, str) else (texts[-1] if texts else None)
    if result is None:
        reply.failed = "no result event"
    elif result.get("status") != "SUCCESS":
        reply.failed = f"the result status is {result.get('status')}"
    if result and isinstance(result.get("duration_seconds"), (int, float)):
        reply.cli_seconds = result["duration_seconds"]
    if table.get("require_reads") and not reads:
        reply.unavailable = "no read_file ran"
    # the usage of the result, else (a timeout, a crash) of the finished steps
    usages = [result["usage"]] if result and isinstance(result.get("usage"), dict) else step_usage
    if usages:
        # output_tokens includes the thinking tokens; the cache reads are apart from the input
        used = {k: sum(count(u.get(k)) for u in usages) for k in ("input_tokens", "output_tokens", "cache_read_tokens")}
        reply.tokens = {"input": used["input_tokens"], "output": used["output_tokens"],
                        "cache_read": used["cache_read_tokens"], "cache_write": None}
        reply.calls = [{"model": table["model"], "in": used["input_tokens"], "cr": used["cache_read_tokens"],
                        "cw5": 0, "cw1": 0, "out": used["output_tokens"]}]
    return reply
