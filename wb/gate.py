"""`wb gate <id>`: the gate of a ready item on each test host, recorded (wb/README.md, "gate").

The run holds the lock of the item (run.take), as `wb deliver`. In a temp clone of the work folder (never the
work folder) it merges origin/<base>, fetched from the recorded origin with push.git_env, into the last head;
then each host of [gate] gets a bundle of the merge, a clean clone in a folder of the run,
~/work/gate-<id>-<head 12>-<run time>, and runs the suite of the kind of [gate.<repo>] under `timeout` on the
host, so a local timeout never leaves a suite running in a folder that a later gate uses; a suite that ends
deletes its folder. gate/<head>/ of the item folder holds the whole output of each host of the last run and, on
a failure, failures.json. It merges nothing and pushes nothing.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shlex
import subprocess
import tempfile
import time
import traceback
from pathlib import Path

from runner import UsageError
from wb import cli, deliver, events, guard, machine, push, run, state

KINDS = ("python", "node")
FINDING = re.compile(r"\[(Critical|High|Medium|Low)\]")
PY_COUNT = re.compile(r"\b([0-9]+) (passed|failed|errors?)\b")
PY_FAILED = re.compile(r"(?:FAILED|ERROR) (.+)")
NODE_COUNT = re.compile(r"# (pass|fail) ([0-9]+)")
NODE_FAILED = re.compile(r"\s*not ok [0-9]+ - (.*)")
MAX_IDS = 20
KILL_AFTER = 30  # the seconds of `timeout --kill-after` on the host: a suite that ignores SIGTERM gets SIGKILL
SSH_FAILED = 255  # the exit of ssh on its own error; a suite that exits 255 is read as an ssh failure too: STOP


def check_config(cfg: dict, st: dict) -> None:
    """A value of a bad type is a usage error; a missing value stops at its use (as deliver.check_config)."""
    table = cfg.get("gate", {})
    if not isinstance(table, dict):
        raise UsageError("the config key gate must be a table: [gate]")
    sub = table.get(deliver.repo_key(st), {})
    if not isinstance(sub, dict):
        raise UsageError(f"the config key gate.{deliver.repo_key(st)} must be a table")
    value = table.get("command_seconds")
    if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                              or not math.isfinite(value) or value <= 0):
        raise UsageError("the config key gate.command_seconds must be a number above 0")
    for key, value in (("hosts", table.get("hosts")), (f"{deliver.repo_key(st)}.hosts", sub.get("hosts"))):
        if value is not None and not (isinstance(value, list) and all(isinstance(h, str) for h in value)):
            raise UsageError(f"the config key gate.{key} must be a list of strings")
    if sub.get("kind") is not None and sub.get("kind") not in KINDS:
        raise UsageError(f"the config key gate.{deliver.repo_key(st)}.kind must be \"python\" or \"node\"")


def findings(step: dict) -> dict:
    """The counts of the finding lines of the reviewer reply, as the 5 counts of a CODE-REVIEW line."""
    text = Path(machine.reply_path(step)).read_text(encoding="utf-8", errors="replace")
    found = [m.group(1).lower() for m in (FINDING.match(line.strip()) for line in text.splitlines()) if m]
    counts = {k: found.count(k) for k in ("critical", "high", "medium", "low")}
    return cli._review(f"CODE-REVIEW: {len(found)} findings ({counts['critical']} critical, {counts['high']} high,"
                       f" {counts['medium']} medium, {counts['low']} low)")


def counts(kind: str, out: str) -> tuple[int, int, list[str]]:
    """(passed, failed, the failed test ids) of the output of a suite; STOP with no count line."""
    lines = out.splitlines()
    if kind == "node":
        found = dict((m.group(1), int(m.group(2))) for line in lines if (m := NODE_COUNT.fullmatch(line.strip())))
        if set(found) != {"pass", "fail"}:
            raise deliver.Stop("no # pass and # fail lines in the node:test output")
        ids = [m.group(1) for line in lines if (m := NODE_FAILED.fullmatch(line))]
        return found["pass"], found["fail"], ids
    summary = next((line for line in reversed(lines) if PY_COUNT.search(line) and not PY_FAILED.match(line)), None)
    if summary is None:
        raise deliver.Stop("no count line in the pytest output")
    sums = {"passed": 0, "failed": 0}
    for n, word in PY_COUNT.findall(summary):
        sums["passed" if word == "passed" else "failed"] += int(n)  # an error is a failed test
    start = max((i for i, line in enumerate(lines) if "short test summary info" in line), default=-1) + 1
    ids = [m.group(1).split(" - ", 1)[0] for line in lines[start:] if (m := PY_FAILED.fullmatch(line.strip()))]
    return sums["passed"], sums["failed"], ids


def git(folder, *args: str, env=None, clean=str) -> str:
    r = subprocess.run([*guard.GIT, *args], cwd=folder, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=600)
    if r.returncode != 0:
        raise deliver.Stop(f"git {args[0]} failed: {clean(r.stderr.strip() or r.stdout.strip())}")
    return r.stdout.strip()


def refresh_base(cfg: dict, st: dict) -> str:
    """Fetch origin/<base> from the recorded origin in a temp bare clone (with push.git_env), then into the work
    folder with no token environment. Returns the sha of origin/<base>."""
    folder, base = st["work"].get("folder"), st["work"].get("base")
    if not folder or not base:
        raise deliver.Stop("no work folder or base branch is recorded for the item")
    unsafe = guard.check_git(folder)
    if unsafe:
        raise deliver.Stop(unsafe)
    url = (st.get("remote") or {}).get("url")
    if not url:
        raise deliver.Stop("no origin URL is recorded for the item")
    try:
        owner, name = push.repo(None, url)
        env, clean = push.git_env(cfg)
    except push.PushError as e:
        raise deliver.Stop(str(e)) from None
    except UnicodeDecodeError:  # its text holds bytes of the file: a fixed text
        raise deliver.Stop("the push token file is not UTF-8") from None
    try:  # an OSError (a full temp file system, no git) is a Stop, cleaned of the token
        with tempfile.TemporaryDirectory(prefix=f"wb-rework-{st['id']}-") as tmp:
            bare = Path(tmp) / "base.git"
            git(tmp, "clone", "-q", "--bare", str(folder), str(bare))
            # the recorded origin, never the work folder's: its local config a step can write
            git(bare, "fetch", "-q", "--no-tags", f"{push.GITHUB}/{owner}/{name}.git",
                f"+refs/heads/{base}:refs/remotes/origin/{base}", env=env, clean=clean)
            git(folder, "fetch", "-q", "--no-tags", str(bare),
                f"+refs/remotes/origin/{base}:refs/remotes/origin/{base}")
            return git(folder, "rev-parse", f"refs/remotes/origin/{base}")
    except OSError as e:
        raise deliver.Stop(clean(e)) from None


def merge(cfg: dict, st: dict, head: str, clone: Path) -> tuple[str | None, str]:
    """The test merge in clone: (None, base sha), or (the conflicted files, base sha)."""
    folder, base = st["work"]["folder"], st["work"]["base"]
    unsafe = guard.check_git(folder)  # the clone reads the work folder
    if unsafe:
        raise deliver.Stop(unsafe)
    url = (st.get("remote") or {}).get("url")
    if not url:
        raise deliver.Stop("no origin URL is recorded for the item")
    try:
        owner, name = push.repo(None, url)
        env, clean = push.git_env(cfg)
    except push.PushError as e:
        raise deliver.Stop(str(e)) from None
    git(clone.parent, "clone", "-q", "--no-checkout", str(folder), str(clone))
    git(clone, "checkout", "-q", "-b", "gate", head)
    git(clone, "config", "user.name", "wb gate")
    git(clone, "config", "user.email", "wb-gate@localhost")
    # the recorded origin, never the work folder's: its local config a step can write
    git(clone, "fetch", "-q", "--no-tags", f"{push.GITHUB}/{owner}/{name}.git",
        f"+refs/heads/{base}:refs/remotes/origin/{base}", env=env, clean=clean)
    sha = git(clone, "rev-parse", f"refs/remotes/origin/{base}")
    r = subprocess.run([*guard.GIT, "merge", "-q", "--no-edit", f"origin/{base}"], cwd=clone, stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    if r.returncode != 0:
        files = git(clone, "diff", "--name-only", "--diff-filter=U").split()
        if not files:
            raise deliver.Stop(f"git merge failed: {(r.stderr or r.stdout).strip()[-300:]}")
        return " ".join(files), sha
    return None, sha


def host_run(cfg: dict, st: dict, kind: str, host: str, bundle: Path, out: Path,
             run_dir: str) -> tuple[int, int, list[str]]:
    """The bundle, the clean clone in ~/<run_dir> and the suite on 1 host; the whole output goes to out."""
    q, d = shlex.quote(st["id"]), "~/" + shlex.quote(run_dir)
    seconds = cfg["gate"].get("command_seconds", 3600)
    deadline = time.monotonic() + seconds  # the whole host: scp and each ssh call
    log = out.open("w", encoding="utf-8")

    def call(argv: list[str], what: str) -> tuple[int, str]:
        left = deadline - time.monotonic()
        try:
            if left <= 0:
                raise subprocess.TimeoutExpired(argv, seconds)
            r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding="utf-8", errors="replace", timeout=left)
        except subprocess.TimeoutExpired as e:
            part = e.output or ""  # the output of the call until the kill: the log stays whole
            log.write(part.decode("utf-8", "replace") if isinstance(part, bytes) else part)
            log.flush()
            raise deliver.Stop(f"{host}: timed out after {seconds:g} s") from None
        except OSError as e:
            raise deliver.Stop(f"{host}: {what} did not run: {e}") from None
        log.write(r.stdout)
        log.flush()
        return r.returncode, r.stdout

    def ssh(command: str) -> tuple[int, str]:
        return call(["ssh", "-o", "BatchMode=yes", host, f"({command}) 2>&1"], "ssh")

    with log:
        code, text = call(["scp", "-q", "-o", "BatchMode=yes", str(bundle), f"{host}:gate-{q}.bundle"], "scp")
        if code != 0:
            raise deliver.Stop(f"{host}: scp failed (exit {code}): {text.strip()[-300:]}")
        setup = (f"mkdir -p ~/work && git clone -q -b gate ~/gate-{q}.bundle {d} ; c=$? ; rm -f ~/gate-{q}.bundle"
                 f" ; [ $c -eq 0 ] || exit $c ; mkdir -p {d}.t")
        if kind == "node":
            setup += f" && cd {d} && npm ci --no-audit --no-fund"
        code, text = ssh(setup)
        if code != 0:
            what = "the clean clone or npm ci" if kind == "node" else "the clean clone"
            raise deliver.Stop(f"{host}: {what} failed (exit {code})")
        limit = max(1, math.ceil(seconds))  # GNU timeout: 0 is no limit, and an exponent is not a number
        # the temp files next to the run folder, not in /tmp: a tmpfs of a test host fills up
        suite = "npm test" if kind == "node" else 'python3 -m pytest -q --basetemp="$PWD.p"'
        code, text = ssh(f'cd {d} && TMPDIR="$PWD.t" timeout --kill-after={KILL_AFTER} {limit} {suite}; code=$?;'
                         f" cd ~ && rm -rf {d} {d}.p {d}.t; exit $code")
    if code == SSH_FAILED:  # the ssh transport failed: the counts of the output may be partial
        raise deliver.Stop(f"{host}: ssh failed in the suite (exit {code})")
    passed, failed, ids = counts(kind, text)
    if code != 0 and not failed:
        raise deliver.Stop(f"{host}: the suite ended with exit {code} and 0 failed")
    return passed, failed, ids


def last_pass_step(st: dict, role: str) -> dict | None:
    """The last step of role with an outcome in the last review pass: after the last builder or rework step.
    A step of an earlier pass reviewed an earlier head, so it is never the step of the gated head."""
    since = max((s["n"] for s in st["steps"] if s["role"] in ("builder", "rework")), default=0)
    return next((s for s in reversed(st["steps"]) if s["role"] == role and s["n"] > since and s.get("outcome")),
                None)


def chain(cfg: dict, item_id: str) -> str:
    st = state.load(cfg, item_id)
    if st["status"] != "ready":
        raise deliver.Stop(f"item {item_id} is not ready (status {st['status']})")
    if deliver.merged(st):
        raise deliver.Stop(f"item {item_id} is merged ({deliver.merged(st)})")
    if st["records"].get("by_hand"):
        raise deliver.Stop(f"item {item_id} is closed by hand")
    head = machine.last_head(st)
    if not head:
        raise deliver.Stop(f"item {item_id} has no head")
    if st.get("pushed") != head:
        raise deliver.Stop(f"the pushed head is not the last head {head}")
    check_config(cfg, st)
    reviewer = deliver.last_step(st, ("reviewer",))
    _, m = deliver.reply_line(reviewer, deliver.MUTANTS, "MUTANTS")
    try:
        mutants = cli._mutants(f"{m.group(1)}/{m.group(2)}")
    except ValueError:
        raise deliver.Stop(f"{m.group(0)}: the gate needs at least 1 mutant and no more killed than"
                           " mutants") from None
    if reviewer["last_line"] not in ("REVIEW: CLOSE", "REVIEW: REWORK"):
        raise deliver.Stop(f"the last line of the reviewer is not a REVIEW line: {reviewer['last_line']}")
    review = findings(reviewer)
    second_step = last_pass_step(st, "second-reviewer")  # an UNAVAILABLE step has no outcome: no second
    second = None
    if second_step:
        line = (second_step.get("last_line") or "").strip()
        try:
            second = cli._review(line) if machine.CODE_REVIEW_LINE.fullmatch(line) else None
        except ValueError:
            pass
        if second is None:
            raise deliver.Stop(f"the last line of the second reviewer is not a CODE-REVIEW line: {line}")
    sub = cfg.get("gate", {}).get(deliver.repo_key(st), {})
    kind = sub.get("kind")
    if kind is None:
        raise deliver.Stop(f"gate.{deliver.repo_key(st)}.kind is not set")
    if "hosts" in sub:  # an empty list of the repo means no hosts, never the gate.hosts
        hosts = sub["hosts"]
        if not hosts:
            raise deliver.Stop(f"no test hosts for {deliver.repo_key(st)}")
    else:
        hosts = cfg["gate"].get("hosts")
        if not hosts:
            raise deliver.Stop("gate.hosts is not set")
    folder = state.item_dir(cfg, item_id) / "gate" / head
    folder.mkdir(parents=True, exist_ok=True)
    for old in [*folder.glob("*.out"), folder / "failures.json"]:  # a rerun never shows an earlier run's results
        old.unlink(missing_ok=True)
    run_dir = f"work/gate-{item_id}-{head[:12]}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    with tempfile.TemporaryDirectory(prefix=f"wb-gate-{item_id}-") as tmp:
        clone = Path(tmp) / "repo"
        conflict, base = merge(cfg, st, head, clone)
        if conflict:
            attempt(cfg, item_id, {}, "conflict")
            return f"CONFLICT {conflict}"
        bundle = Path(tmp) / "gate.bundle"
        git(clone, "bundle", "create", "-q", str(bundle), "gate")
        results = {h: host_run(cfg, st, kind, h, bundle, folder / f"{h}.out", run_dir) for h in hosts}
    passed, failed = sum(r[0] for r in results.values()), sum(r[1] for r in results.values())
    hosts = {h: {"passed": r[0], "failed": r[1]} for h, r in results.items()}
    if failed:
        rows = [{"host": h, "test": t} for h, r in results.items() for t in r[2]]
        path = folder / "failures.json"
        state.write_json(path, rows)
        events.append(cfg, "gate_failed", item_id, head=head, passed=passed, failed=failed,
                      tests=[r["test"] for r in rows[:MAX_IDS]])
        attempt(cfg, item_id, hosts, "fail")
        return f"FAIL {passed}/{failed} - {path}"
    args = argparse.Namespace(kind="gate", host_passed=passed, host_failed=0, review=review,
                              reviewer="CLOSE" if reviewer["last_line"] == "REVIEW: CLOSE" else "REWORK",
                              mutants=mutants, second=second,
                              second_seconds=second_step["seconds"] if second else None, hosts=hosts)
    with state.answer_lock(cfg, item_id):
        st = state.load(cfg, item_id)
        cli._apply(cfg, args, st)  # the code of `wb record gate`, which refuses while this run holds the lock
        st["records"]["gates"][-1]["base"] = base
        st["records"]["gate_last"] = {"head": st.get("pushed"), "result": "pass"}
        state.save(cfg, st)
    return f"PASS {head} base={base} passed={passed}"


def attempt(cfg: dict, item_id: str, hosts: dict, result: str) -> None:
    """A FAIL or a CONFLICT: the attempt of the head saved under the answer lock, as the record of a PASS, then 1
    `gate` event."""
    with state.answer_lock(cfg, item_id):
        st = state.load(cfg, item_id)
        n = cli._gate_attempt(st)
        st["records"]["gate_last"] = {"head": st.get("pushed"), "result": result}
        state.save(cfg, st)
    cli._gate_event(cfg, st, hosts, result, n)


def gate(cfg: dict, item_id: str) -> str:
    """The foreground run: PASS, FAIL, CONFLICT or STOP <reason>; a STOP writes the `stop` event, as deliver."""
    result = result_of(cfg, item_id)
    if result.startswith("STOP "):
        text = result[len("STOP "):]
        key = events.key("stop", f"{deliver.head_of(cfg, item_id)}\n{text}")
        events.append(cfg, "stop", item_id, text=text, key=key)
    return result


def result_of(cfg: dict, item_id: str) -> str:
    try:
        state.load(cfg, item_id)  # an unknown id makes no item folder
    except UsageError as e:
        return f"STOP {e}"
    path = run.lock_path(cfg, item_id)
    try:
        fd = run.take(path)
    except run.Busy as e:
        return f"STOP {e}"
    try:
        return chain(cfg, item_id)
    except deliver.Stop as e:
        return f"STOP {e}"
    except Exception as e:  # the log still ends with 1 result line
        traceback.print_exc()
        return f"STOP {type(e).__name__}: {' '.join(str(e).split())[:300]}"
    finally:
        run.release(path, fd)
