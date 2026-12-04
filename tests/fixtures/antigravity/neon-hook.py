#!/usr/bin/python3 -I
"""PreToolUse hook of the Neon review (from the #723 hook, made read-only).

In print mode agy declares read_file, run_command, write_file, edit_file, search_web, manage_task ... but no
grep or glob tool (probe p1). So the read-only set is: read_file (and the read tool names of the full list, in case
they appear), finish, and run_command for 1 read-only command with no shell syntax: grep/egrep/fgrep, find (no
-exec, -execdir, -ok, -okdir, -delete, -fprint*, -fls), ls, wc, cat, head, nl. No git (as #707: no git), no write,
no redirect, no pipe, no ;, &, $, backtick, parentheses or newline. Every path (an argument that starts with /, ~
or file:, or holds ..) must be inside the work folder (the clone) or its inputs folder.
Each call is logged (tool name, decision, argument names, path arguments, the command line) to
$HOME/neon-run-hook.jsonl."""
import json, os, re, shlex, sys, time

READ = {"read_file", "view_file", "grep_search", "find_by_name", "list_dir"}
FREE = {"finish"}
CMDS = {"grep", "egrep", "fgrep", "find", "ls", "wc", "cat", "head", "nl"}
FIND_BAD = re.compile(r"^-(exec|execdir|ok|okdir|delete|fprint|fprint0|fprintf|fls)$")
META = re.compile(r"[;&|`$<>()\n\r\\]")
ROOTS = [r for r in (os.environ.get("NEON726_WORK"), os.environ.get("NEON726_INPUTS")) if r]


def is_path(v):
    return v.startswith("/") or v.startswith("~") or v.startswith("file:") or ".." in v


def inside(p):
    if p.startswith("file://"):
        p = p[7:]
    p = os.path.expanduser(p)
    if not os.path.isabs(p):
        p = os.path.join(ROOTS[0], p)
    real = os.path.realpath(p)
    return any(real == r or real.startswith(r.rstrip("/") + "/") for r in ROOTS)


def paths_in(args):
    out = []
    def walk(v):
        if isinstance(v, dict):
            for x in v.values(): walk(x)
        elif isinstance(v, list):
            for x in v: walk(x)
        elif isinstance(v, str) and is_path(v):
            out.append(v)
    walk(args)
    return out


def command_ok(line):
    if META.search(line):
        return False, "ADO 726: 1 read-only command, no shell syntax (no ; & | $ ` < > ( ) \\ or newline)", []
    try:
        words = shlex.split(line)
    except ValueError:
        return False, "ADO 726: the command could not be parsed", []
    if not words or words[0] not in CMDS:
        return False, "ADO 726: run_command allows only grep, find, ls, wc, cat, head, nl (read-only; no git)", []
    if words[0] == "find" and any(FIND_BAD.match(w) for w in words[1:]):
        return False, "ADO 726: find with -exec, -ok, -delete or -fprint is not allowed", []
    ps = [w for w in words[1:] if is_path(w)]
    if any(not inside(p) for p in ps):
        return False, "ADO 726: read only the files of the work folder and of the inputs folder", ps
    return True, "", ps


def decide(call):
    name = str(call.get("name") or "")
    args = call.get("args") or {}
    if not ROOTS:
        return "deny", "ADO 726: the hook has no work folder", []
    if name in FREE:
        return "allow", "", []
    if name == "run_command":
        ok, why, ps = command_ok(str(args.get("CommandLine") or ""))
        return ("allow" if ok else "deny"), why, ps
    if name not in READ:
        return "deny", "ADO 726: this review is read-only: read_file, and run_command for grep, find, ls, wc, cat, head, nl", []
    ps = paths_in(args)
    if any(not inside(p) for p in ps):
        return "deny", "ADO 726: read only the files of the work folder and of the inputs folder", ps
    return "allow", "", ps


try:
    data = json.load(sys.stdin)
    call = data.get("toolCall") or {}
    d, why, ps = decide(call)
    a = call.get("args") if isinstance(call.get("args"), dict) else {}
    rec = {"t": time.strftime("%H:%M:%S"), "tool": call.get("name"), "decision": d, "arg_names": sorted(a),
           "paths": ps[:10], "command": str(a.get("CommandLine"))[:300] if "CommandLine" in a else None}
except Exception as e:  # an unreadable call is denied
    d, why, rec = "deny", f"ADO 726: the hook could not read the call ({type(e).__name__})", {"error": type(e).__name__}
try:
    with open(os.path.join(os.environ.get("HOME", "/tmp"), "neon-run-hook.jsonl"), "a") as f:
        f.write(json.dumps(rec) + "\n")
except OSError:
    pass
print(json.dumps({"decision": d, **({"reason": why} if why else {})}))
