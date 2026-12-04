#!/usr/bin/python3 -I
"""`claude` in the write mode of scripts/wrap-codex.sh: a Codex self-review runs Codex, read-only, not a Claude CLI.

The wrap binds this file read-only as `claude` into the bin folder first on PATH, and gives it the CLI path
(WB_CODEX_CLI) and the model (WB_CODEX_MODEL). The prompt is the value of -p/--print or the first other argument
that is not the value of a known option, else stdin; the other flags are ignored. It runs

    <cli> exec --json --ephemeral --ignore-user-config --ignore-rules -s read-only -c web_search="disabled"
          --disable <each tool feature> -m <model> -C <cwd> -

with the prompt on stdin and without CLAUDE_CODE_OAUTH_TOKEN, prints a Claude-like JSON result ({"type": "result",
"subtype", "is_error", "result", "duration_ms"}; the result is the last agent message, else stderr) and exits with
the CLI's exit code (1 for an error event with exit 0). Each call appends 1 JSON line to $HOME/.wb-nested.jsonl:
time, seconds, exit (the same exit code as the shim's), status (null: codex has none), quota (false: no quota form) and code_review (the last
CODE-REVIEW: line of the result, else null). The step can write that file: it is evidence, not proof.
Self-contained: it runs under python3 -I in the wrap and imports nothing of the repo."""
import datetime, json, os, subprocess, sys, time

# the claude options that take a value: their value is not the prompt
VALUED = {"--output-format", "--input-format", "--model", "--fallback-model", "--permission-mode", "--max-turns",
          "--system-prompt", "--append-system-prompt", "--allowedTools", "--allowed-tools", "--disallowedTools",
          "--disallowed-tools", "--tools", "--add-dir", "--settings", "--setting-sources", "--mcp-config",
          "--session-id", "--resume", "-r", "--agents", "--effort", "--max-budget-usd", "--json-schema"}
# the same list as FEATURES of scripts/wrap-codex.sh
FEATURES = ("apps", "plugins", "remote_plugin", "browser_use", "browser_use_external", "browser_use_full_cdp_access",
            "browser_annotation_api", "computer_use", "in_app_browser", "image_generation", "view_image",
            "multi_agent", "tool_suggest", "skill_mcp_dependency_install", "skill_search", "hooks", "goals",
            "realtime_conversation", "daemon_auto_start", "in_app_chat", "in_app_dictation", "in_app_local_automation",
            "in_app_updates", "in_app_voice", "plugin_sharing", "workspace_dependencies")


def prompt_of(args):
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-p", "--print") and i + 1 < len(args) and not args[i + 1].startswith("-"):
            return args[i + 1]
        if a in VALUED:
            i += 2
            continue
        if not a.startswith("-"):
            return a
        i += 1
    return sys.stdin.read()


def main(args):
    start, t0 = datetime.datetime.now(datetime.timezone.utc), time.monotonic()
    prompt = prompt_of(args)
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_OAUTH_TOKEN"}
    cmd = [os.environ.get("WB_CODEX_CLI", ""), "exec", "--json", "--ephemeral", "--ignore-user-config",
           "--ignore-rules", "-s", "read-only", "-c", 'web_search="disabled"',
           *[x for f in FEATURES for x in ("--disable", f)],
           "-m", os.environ.get("WB_CODEX_MODEL", ""), "-C", os.getcwd(), "-"]
    try:
        p = subprocess.run(cmd, env=env, input=prompt, capture_output=True, text=True, errors="replace")
        code, out, err = p.returncode, p.stdout, p.stderr
    except (OSError, ValueError) as e:  # no CLI, a NUL byte
        code, out, err = 127, "", f"the CLI does not start: {e}"
    text, error = None, None
    for line in out.splitlines():  # the JSONL events of codex exec --json
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        item = ev.get("item")
        if ev.get("type") == "item.completed" and isinstance(item, dict) and isinstance(item.get("text"), str) \
                and (item.get("type") or item.get("item_type")) in ("agent_message", "assistant_message"):
            text = item["text"]  # the last message is the final one
        elif ev.get("type") in ("turn.failed", "error"):
            error = ev
    failed = code != 0 or error is not None or text is None
    code = code if code else (1 if failed else 0)  # the effective exit: the nested line and the return share it
    if text is None:
        text = err.strip() or (json.dumps(error) if error else out.strip())
    reviews = [x.strip() for x in text.splitlines() if x.strip().startswith("CODE-REVIEW:")]
    seconds = time.monotonic() - t0
    line = {"time": start.isoformat(timespec="seconds").replace("+00:00", "Z"), "seconds": round(seconds, 3),
            "exit": code, "status": None, "quota": False, "code_review": reviews[-1] if reviews else None}
    try:
        with open(os.path.join(os.environ.get("HOME", "/tmp"), ".wb-nested.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
    except OSError:
        pass
    print(json.dumps({"type": "result", "subtype": "error_during_execution" if failed else "success",
                      "is_error": failed, "result": text, "duration_ms": int(seconds * 1000)}))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
