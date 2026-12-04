#!/usr/bin/python3 -I
"""`claude` in the write mode of scripts/wrap-neon.sh: a Neon self-review runs Neon, not a Claude CLI.

The wrap binds this file read-only as `claude` into the bin folder first on PATH, and gives it the CLI path
(WB_NEON_CLI) and the model (WB_NEON_MODEL). The prompt is the value of -p/--print or the first other argument
that is not the value of a known option, else stdin; the other flags are ignored (the hook is the gate). It runs

    <cli> -p <prompt> --model <model> --output-format json --dangerously-skip-permissions --disable-slash-commands

with WB_NEON_REVIEW=1 (the hook then allows the review tools only), without CLAUDE_CODE_OAUTH_TOKEN, with GIT_ENV
in place of each GIT_ variable (no hook, fsmonitor or pager, and diff.ignoreSubmodules=all as a default only: a
.gitmodules can override it; scripts/neon-hook.py checks the rest of the config and denies git in a repo with a
submodule) and GNUPGHOME=/dev/null (no gpg.conf of the step home), prints a
Claude-like JSON result ({"type": "result", "subtype", "is_error", "result", "duration_ms"}) and exits with the
CLI's exit code. Each call appends 1 JSON line to $HOME/.wb-nested.jsonl: time, seconds, exit, status, quota and
code_review (the last CODE-REVIEW: line of the result, else null). The step can write that file: it is evidence,
not proof.

The freeze: in the wrap (pid 1 of /proc is bwrap, or /proc/1 can not be read) the shim first sends SIGSTOP to each
process of /proc but pid 1 and itself (the outer CLI too), and scans again until it finds no new one (at most 20
scans), so that no background job of the build changes the git config that the hook checked before git reads it.
After each scan it waits (a bounded wait) until each thread of each process that it stopped is in state T or t, or
the process is gone, before it scans again. Before the freeze it takes an exclusive, nonblocking flock on its own
file (a read-only copy of each wrap), so that 2 calls at the same time can not stop each other. In finally it sends
SIGCONT to each, then prints. No lock, a process that it can not stop or that does not stop in the wait, or 20 scans,
fails the call: no CLI run, exit 1 and the reason as the status of the nested line."""
import datetime, fcntl, json, os, re, signal, subprocess, sys, time

# the claude options that take a value: their value is not the prompt
VALUED = {"--output-format", "--input-format", "--model", "--fallback-model", "--permission-mode", "--max-turns",
          "--system-prompt", "--append-system-prompt", "--allowedTools", "--allowed-tools", "--disallowedTools",
          "--disallowed-tools", "--tools", "--add-dir", "--settings", "--setting-sources", "--mcp-config",
          "--session-id", "--resume", "-r", "--agents", "--effort", "--max-budget-usd", "--json-schema"}
QUOTA = re.compile(r"RESOURCE_EXHAUSTED|Individual quota reached")
# the git of the nested review runs no program of the repo that the build wrote: each GIT_ variable of the build is
# dropped, and these are set: no hooks (git status writes the index and runs .git/hooks/post-index-change), no
# fsmonitor, no optional index write, no pager, no global or system config, and diff.ignoreSubmodules=all. That last
# one is only a default: a submodule.<name>.ignore entry of a .gitmodules (the build writes it, no commit needed)
# overrides it, and git status and git diff then run the filter or textconv driver of the submodule's own config.
# So scripts/neon-hook.py denies git in a repo with a gitlink; it checks the rest of the config of the repo, and
# accepts these 3 entries (GIT_SHIM).
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0", "GIT_PAGER": "cat",
           "GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null",
           "GIT_CONFIG_KEY_1": "core.fsmonitor", "GIT_CONFIG_VALUE_1": "false",
           "GIT_CONFIG_KEY_2": "diff.ignoreSubmodules", "GIT_CONFIG_VALUE_2": "all"}
# the test seams of the freeze: module globals, not the environment, which the build controls
PROC = "/proc"
KILL = os.kill
SCANS = 20
SLEEP = time.sleep
POLLS, POLL = 200, 0.01  # the wait for a stop: at most 200 polls, 0.01 s apart
LOCK = __file__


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


def in_wrap():
    """True when pid 1 of PROC is bwrap or can not be read (fail closed)."""
    try:
        with open(os.path.join(PROC, "1", "comm"), encoding="utf-8") as f:
            return f.read().strip() == "bwrap"
    except (OSError, ValueError):
        return True


def lock(held):
    """An exclusive, nonblocking flock on LOCK; its fd appended to held. None, else the reason why the call fails."""
    try:
        fd = os.open(LOCK, os.O_RDONLY)
    except OSError as e:
        return f"the freeze can not open its lock: {e.strerror or e}"
    held.append(fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        return f"the freeze can not take its lock (another call is running): {e.strerror or e}"
    return None


def running(pid):
    """The threads of pid that are not stopped (state T or t), dead (Z, X) or gone."""
    base = os.path.join(PROC, str(pid), "task")
    try:
        tids = sorted(os.listdir(base), key=lambda x: (len(x), x))
    except FileNotFoundError:
        return []  # the process ended
    out = []
    for tid in tids:
        try:
            with open(os.path.join(base, tid, "stat"), encoding="utf-8", errors="replace") as f:
                state = f.read().rpartition(")")[2].split()[:1]
        except FileNotFoundError:
            continue  # the thread ended
        if state[:1] not in (["T"], ["t"], ["Z"], ["X"]):
            out.append(tid)
    return out


def settle(pids):
    """Waits until each of pids is stopped or gone. None, else the reason why the call fails."""
    for i in range(POLLS + 1):
        try:
            left = [p for p in pids if running(p)]
        except OSError as e:
            return f"the freeze can not read the state of a process: {e.strerror or e}"
        if not left:
            return None
        if i < POLLS:
            SLEEP(POLL)
    return f"the freeze sent SIGSTOP but process {left[0]} is not stopped after {POLLS * POLL:g} s"


def freeze(stopped):
    """SIGSTOP to each process of PROC but pid 1 and this one, appended to stopped, then a wait until each is stopped,
    until a scan finds no new one. None, else the reason why the call fails."""
    done = {1, os.getpid()}
    for _ in range(SCANS):
        try:
            new = sorted(int(x) for x in os.listdir(PROC) if x.isdigit() and int(x) not in done)
        except OSError as e:
            return f"the freeze can not read {PROC}: {e.strerror or e}"
        if not new:
            return None
        sent = []
        for pid in new:
            done.add(pid)
            try:
                KILL(pid, signal.SIGSTOP)
            except ProcessLookupError:
                continue  # it ended
            except OSError as e:
                return f"the freeze can not stop process {pid}: {e.strerror or e}"
            stopped.append(pid)
            sent.append(pid)
        why = settle(sent)  # a child that a thread forked before its stop shows in the next scan
        if why:
            return why
    return f"the freeze found new processes in each of {SCANS} scans"


def main(args):
    start, t0 = datetime.datetime.now(datetime.timezone.utc), time.monotonic()
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_OAUTH_TOKEN" and not k.startswith("GIT_")}
    env.update(GIT_ENV, WB_NEON_REVIEW="1", GNUPGHOME="/dev/null")  # a signature check reads no gpg.conf of the step
    cmd = [os.environ.get("WB_NEON_CLI", ""), "-p", prompt_of(args), "--model", os.environ.get("WB_NEON_MODEL", ""),
           "--output-format", "json", "--dangerously-skip-permissions", "--disable-slash-commands"]
    stopped, held = [], []
    try:
        why = (lock(held) or freeze(stopped)) if in_wrap() else None
        if why:
            code, out, err = 1, "", why
        else:
            try:
                p = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                   errors="replace")
                code, out, err = p.returncode, p.stdout, p.stderr
            except (OSError, ValueError) as e:  # no CLI, a prompt too long for 1 argument, a NUL byte
                code, out, err = 127, "", f"the CLI does not start: {e}"
    finally:
        for pid in stopped:
            try:
                KILL(pid, signal.SIGCONT)
            except OSError:
                pass
        for fd in held:
            os.close(fd)  # frees the lock, after the SIGCONT
    try:
        res = json.loads(out)
    except ValueError:
        res = None
    if isinstance(res, dict) and res.get("event") == "result" and isinstance(res.get("result"), dict):
        res = res["result"]  # the result event of the stream form
    res = res if isinstance(res, dict) else {}
    status = why or (res.get("status") if isinstance(res.get("status"), str) else None)
    text = res.get("response") if isinstance(res.get("response"), str) else (err.strip() or out.strip())
    failed = code != 0 or status not in (None, "SUCCESS")
    # the response is the reviewer's text, which may quote the form: only the other fields, or a stdout that is no JSON
    other = json.dumps({k: v for k, v in res.items() if k != "response"}) if res else out
    reviews = [x.strip() for x in text.splitlines() if x.strip().startswith("CODE-REVIEW:")]
    seconds = time.monotonic() - t0
    line = {"time": start.isoformat(timespec="seconds").replace("+00:00", "Z"), "seconds": round(seconds, 3),
            "exit": code, "status": status, "quota": bool(QUOTA.search(other + "\n" + err)),
            "code_review": reviews[-1] if reviews else None}
    try:
        with open(os.path.join(os.environ.get("HOME", "/tmp"), ".wb-nested.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
    except OSError:
        pass
    print(json.dumps({"type": "result", "subtype": "error_during_execution" if failed else "success",
                      "is_error": failed, "result": text, "duration_ms": int(seconds * 1000)}))
    return code if code else (1 if failed else 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
