"""The third review (wb/README.md): at Medium and High tier, with review.third_reviewer on, the run-next that sets
an item ready starts 1 detached child `python -m wb third-review <id> --head <sha>` for the pushed head and goes
on. The child takes no lock of the item and writes no state: only third/<sha7>/ of the item folder, 1 section
of third-review.md and, for a done review, 1 step_end event (role third-reviewer, head, status OK, seconds, usd and
the findings of its CODE-REVIEW last line). It claims its head with third/<sha7>/head.lock, so 2 children of 1 head never share a snapshot. Its findings never count in the verdict; the main session files each valid one as a Bug.

The child reviews a snapshot, <work.home>/<id>-n<sha7>: a clone of the work folder at the head with no remote,
since a rework may change the work folder. Beside it, <snapshot>.step holds the step home and the inputs (the spec,
the replies and answers of the second review, and diff.patch from the base to the head). It runs 1 step of
prompts/code-review.md on the runner of [roles.third-reviewer], never retried, then keeps the hook log in its run
folder and removes the snapshot and the step folder, after an error or a TIMEOUT too: no sign-in copy stays.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

from runner import ROOT, UsageError
from runner.step import _utc, run_step
from wb import events, guard, intake, machine, review_pr, run, state

TIERS = ("Medium", "High")
TIMEOUT = 900  # seconds of the 1 step
# The credential classes that stop the review; any other class of the guard is recorded, and the review runs
STOP = ("jwt", "github-token", "anthropic-key", "openrouter-key", "openai-key", "supabase-key", "ado-token")
PATTERNS = ("patterns.txt",)


def folder(cfg: dict, item_id: str, sha: str) -> Path:
    return state.item_dir(cfg, item_id) / "third" / sha[:7]


def start(cfg: dict, st: dict) -> None:
    """After the save of ready: 1 child for the pushed head, when the switch is on at Medium or High tier and the
    head has no folder yet (a new head starts its own child; an older one goes on). It never waits for the child."""
    sha = st.get("pushed")
    if not ((cfg.get("review") or {}).get("third_reviewer") and st["tier"] in TIERS and sha):
        return
    where = folder(cfg, st["id"], sha)
    if where.exists():
        return
    try:
        run.spawn([sys.executable, "-m", "wb", "third-review", st["id"], "--head", sha], where / "run.log")
    except OSError as e:  # optional: the item stays ready, also when the record fails
        with suppress(OSError):
            finish(cfg, st["id"], {"status": "not run", "reason": f"the child did not start: {e}", "head": sha,
                                   "start": _utc(), "end": _utc(), "run_folder": str(where)})


def text(r: dict) -> str:
    if r.get("status") == "done":
        return f"done: {r.get('last_line')}"
    return f"not run: {r.get('reason')}" if r.get("status") == "not run" else str(r.get("status"))


def list_path(cfg: dict, item_id: str) -> Path:
    return state.item_dir(cfg, item_id) / "third-review.md"


def lines(cfg: dict, item_id: str) -> list[str]:
    """The lines of wb status <id>: 1 for each run."""
    path = list_path(cfg, item_id)
    return [f"  third review {str(r.get('head'))[:7]}: {text(r)} (list: {path})"
            for r in runs(state.item_dir(cfg, item_id))]


def finish(cfg: dict, item_id: str, r: dict, status: bool = True) -> None:
    """The end of 1 run: status.json, then 1 section of the list. status=False: the section only, for a run that
    found its head held (the status.json is the holder's)."""
    if status:
        state.write_json(Path(r["run_folder"]) / "status.json", r)
    findings = "None: the review did not run."
    if "seconds" in r:  # the step ran: its reply, also of a run that is not done (unpriced, TIMEOUT)
        try:
            findings = (review_pr.reply_bytes(r).decode("utf-8", errors="replace").rstrip("\n")
                        or "None: the reply has no text.")
        except OSError as e:
            findings = f"The reply can not be read: {e}"
    out = [f"## Third review of {r['head'][:7]}", "",
           f"- Head: {r['head']}",
           f"- Time: {r['end']}",
           f"- Status: {r['status']}",
           f"- Last line: {r['last_line']}" if r["status"] == "done" else f"- Reason: {r['reason']}",
           f"- Run folder: {r['run_folder']}",
           f"- Guard classes: {', '.join(r.get('classes') or []) or 'none'}"]
    if "seconds" in r:
        out.append(f"- Seconds: {r['seconds']}, USD: {r['usd']} (list price)")
    if r.get("cleanup"):
        out.append(f"- Cleanup: {'; '.join(r['cleanup'])}")
    out += ["", "### Findings", "", findings, "", "Check each against the code; file each valid one as a Bug.", "", ""]
    with open(list_path(cfg, item_id), "a", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(out))
    if r["status"] == "done":
        events.append(cfg, "step_end", item_id, role="third-reviewer", head=r["head"], status="OK",
                      seconds=r["seconds"], usd=r["usd"], **machine.findings("third-reviewer", r))


def read(where: Path) -> dict | None:
    """status.json of 1 run, or None: running (pid, token, start), done (last_line, seconds, usd) or not run
    (reason). A running file whose PID is dead reads as not run: interrupted; no reader writes."""
    try:
        data = json.loads((where / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("status") == "running" and not run.alive(data.get("pid"), data.get("token")):
        return {**data, "status": "not run", "reason": "interrupted"}
    return data


def runs(item_dir: Path) -> list[dict]:
    """The status of each run of the item, oldest first; a folder with no status.json yet is left out."""
    found = [r for p in sorted((item_dir / "third").glob("*")) if p.is_dir() and (r := read(p))]
    return sorted(found, key=lambda r: str(r.get("start")))


def _git(cwd, *args: str) -> str:
    r = machine._git(cwd, *args)
    if r.returncode != 0:
        raise UsageError(f"git {args[0]} failed: {' '.join(r.stderr.split())}")
    return r.stdout


def snapshot(st: dict, sha: str, snap: Path) -> None:
    """A clone of the work folder at sha, with no remote."""
    unsafe = guard.check_git(st["work"]["folder"])
    if unsafe:
        raise UsageError(unsafe)
    _git(None, "clone", "-q", "--no-checkout", st["work"]["folder"], str(snap))
    _git(snap, "checkout", "-q", "--detach", sha)
    _git(snap, "remote", "remove", "origin")


def write_inputs(st: dict, sha: str, snap: Path, inputs_dir: Path, run_dir: Path) -> tuple[Path, list[str]]:
    """The copies of the inputs of the second review, diff.patch and the prompt; (the prompt, the texts of the
    spec, the replies and the answers)."""
    spec = machine._copy(st["spec"]["path"], inputs_dir / "spec.md")
    replies = [(s, machine._copy(machine.reply_path(s), inputs_dir / f"reply-{s['n']:03d}-{s['role']}.txt"))
               for s in machine.inputs(st, "second-reviewer")]
    answers = [machine._copy(a, inputs_dir / f"answer-{k:03d}.md") for k, a in enumerate(st["answers"], 1)]
    diff = inputs_dir / "diff.patch"
    base = st["remote"]["base_sha"]
    diff.write_text(_git(snap, "diff", "--no-color", "--no-ext-diff", "--no-textconv", f"{base}...{sha}"),
                    encoding="utf-8")
    lines = ["# Inputs", "",
             f"- Item: {st['id']}",
             f"- Spec: {spec}",
             f"- Work folder: {snap}",
             f"- Branch: {st['work']['branch']}",
             f"- Base: {st['work']['base']}"]
    lines += [f"- Reply of step {s['n']} ({s['role']}): {p}" for s, p in replies]
    lines += [f"- Owner answer: {a}" for a in answers]
    lines += [f"- Diff: {diff}", "", "You can not run git: the Diff file holds the diff from the base to the head."]
    prompt = run_dir / "prompt.md"
    prompt.write_bytes(("\n".join(lines) + "\n\n").encode("utf-8")
                       + (ROOT / "prompts" / machine.PROMPTS["second-reviewer"]).read_bytes())
    texts = [Path(p).read_text(encoding="utf-8", errors="replace") for p in [spec, *(p for _, p in replies), *answers]]
    return prompt, texts


def scan(snap: Path, base: str, run_dir: Path, texts: list[str]) -> list[str]:
    """The classes that the guard finds in the added lines since base and in texts, with scripts/patterns.txt.
    The scan file and the patterns go to run_dir, never to the item folder,
    whose guard.txt a parallel run-next writes. Raises UsageError when the scan does not run."""
    try:
        lines, _ = guard.scan_text(snap, base, run_dir / "guard.index", texts)
    except guard.GuardError as e:
        raise UsageError(f"the secret guard did not run: {e}") from None
    file, patterns = run_dir / "guard.txt", run_dir / "patterns.txt"
    file.write_bytes("\n".join(lines).replace("\0", " ").encode("utf-8"))  # a NUL makes grep skip the file
    patterns.write_bytes(b"\n".join((ROOT / "scripts" / p).read_bytes() for p in PATTERNS))
    bash, why = guard.find_bash()
    if bash is None:
        raise UsageError(f"the secret guard did not run: {why}")
    env = {**{k: v for k, v in os.environ.items() if k != "WORKBENCH_DENYLIST"}, "WORKBENCH_PATTERNS": str(patterns)}
    r = subprocess.run([bash, str(ROOT / "scripts" / "secret-scan.sh"), "--message", file.as_posix()],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    classes = sorted({cls for _, cls in guard.HIT.findall(r.stdout)})
    if r.returncode == 0 or (r.returncode == 1 and classes):
        return classes
    raise UsageError(f"the secret scan exited with code {r.returncode}")


def stops(classes: list[str]) -> list[str]:
    return [c for c in classes if c in STOP or c.startswith("google-")]


def _review(cfg: dict, personas: dict, st: dict, sha: str, run_dir: Path, snap: Path, step: Path) -> dict:
    entry = (personas.get("roles") or {}).get("third-reviewer")
    runner = entry.get("runner") if isinstance(entry, dict) else None
    if not runner:
        return {"status": "not run", "reason": "no runner: the role map has no [roles.third-reviewer]"}
    for old in (snap, step):  # of a child of this head that died
        if os.path.lexists(old):
            machine.clear_step_dir(old)
    snapshot(st, sha, snap)
    (step / "home").mkdir(parents=True)
    (step / "inputs").mkdir()
    prompt, texts = write_inputs(st, sha, snap, step / "inputs", run_dir)
    classes = scan(snap, st["remote"]["base_sha"], run_dir, texts)
    found = {"classes": classes}
    if stops(classes):
        return {"status": "not run", "reason": f"the secret guard found {', '.join(stops(classes))}", **found}
    c = run_step(snap, prompt, TIMEOUT, runner, run_dir, cfg=cfg)
    out = {"seconds": c["seconds"], "usd": c["usd"], **found}
    if c["status"] != "OK":
        return {"status": "not run", "reason": f"{c['status']}: {c['reason']}", **out}
    if c["usd"] == "unpriced":
        return {"status": "not run", "reason": "unpriced: cost/prices.json has no price for its model", **out}
    return {"status": "done", "last_line": c["last_line"], **out}


def snapshot_path(cfg: dict, item_id: str, sha: str) -> Path:
    return intake.work_home(cfg) / f"{item_id}-n{sha[:7]}"


def is_item(cfg: dict, name: str) -> bool:
    """name, a folder of work.home, is the work folder of an item. A snapshot name, <id>-n<sha7>, can be longer
    than an item id: it is checked as a folder name, never with state.check_id."""
    return (state.home(cfg) / name / "state.json").is_file()


def leftovers(cfg: dict, item_id: str, cleanup: list[str]) -> None:
    """Removes the snapshot and step folders of the dead children of the item (a KILL, a reboot): they can hold a
    sign-in copy. The pick is a status read with no claim, so each picked head is claimed with no wait, read again
    under its claim, and cleared only while it holds the claim and still reads interrupted: a head that a restart
    holds or runs again is skipped. The step folder first; never the work folder of an item. Each problem goes to
    cleanup."""
    for r in runs(state.item_dir(cfg, item_id)):
        if r.get("reason") != "interrupted":
            continue
        head = str(r.get("head"))
        try:
            where = folder(cfg, item_id, head)
            held = claim(where)
        except OSError as e:
            cleanup.append(f"the head {head[:7]} was not claimed: {e}")
            continue
        if held is None:  # a restart of the head holds it
            continue
        try:
            now = read(where)
            snap = snapshot_path(cfg, item_id, head)
            if not now or now.get("reason") != "interrupted" or is_item(cfg, snap.name):
                continue
            for path in (snap.with_name(snap.name + ".step"), snap):
                try:
                    if os.path.lexists(path):
                        machine.clear_step_dir(path)
                except UsageError as e:
                    cleanup.append(str(e))
        finally:
            run._unlock(held)


def claim(run_dir: Path) -> int | None:
    """The claim of 1 head: a non-blocking OS lock on <run_dir>/head.lock, or None when another run holds it.
    The OS ends it when its child dies; it is never inherited, and no command of the item takes it."""
    fd = os.open(run_dir / "head.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if run.WINDOWS:
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def review(cfg: dict, personas: dict, item_id: str, sha: str) -> dict:
    """The child: 1 review of sha; its end status. It writes only folder() and 1 section of the list. It claims
    the head before it touches the snapshot: a second child of the head records not run and touches nothing."""
    run_dir = folder(cfg, item_id, sha)
    run_dir.mkdir(parents=True, exist_ok=True)
    began = _utc()
    held = claim(run_dir)
    if held is None:  # the status.json and the snapshot are the holder's
        result = {"status": "not run", "reason": "another run holds this head", "head": sha, "start": began,
                  "end": _utc(), "run_folder": str(run_dir), "cleanup": []}
        finish(cfg, item_id, result, status=False)
        return result
    try:
        return _claimed(cfg, personas, item_id, sha, run_dir, began)
    finally:
        run._unlock(held)


def _claimed(cfg: dict, personas: dict, item_id: str, sha: str, run_dir: Path, began: str) -> dict:
    live = read(run_dir)
    if live and live.get("status") == "running":  # a live child with no claim (an older wb): its snapshot is in use
        raise UsageError(f"a third review of {sha[:7]} is running (pid {live.get('pid')})")
    state.write_json(run_dir / "status.json", {"status": "running", "pid": os.getpid(),
                                               "token": run.start_token(os.getpid()), "start": began, "head": sha})
    snap = snapshot_path(cfg, item_id, sha)
    step = snap.with_name(snap.name + ".step")
    clash = True  # until checked: a folder that may be the work folder of another item is never touched
    cleanup = []
    try:  # every error after the running status: not run, and the cleanup below still runs
        clash = is_item(cfg, snap.name)
        if clash:
            result = {"status": "not run", "reason": f"the snapshot folder {snap} is the work folder of item"
                                                     f" {snap.name}"}
        else:
            result = _review(cfg, personas, state.load(cfg, item_id), sha, run_dir, snap, step)
    except Exception as e:  # optional: any error is not run
        result = {"status": "not run", "reason": f"{type(e).__name__}: {' '.join(str(e).split())}"}
    try:
        hook = step / "home" / "neon-hook.jsonl"
        if not clash and hook.is_file() and not hook.is_symlink():
            shutil.copyfile(hook, run_dir / "neon-hook.jsonl")
    except OSError as e:
        cleanup.append(f"the hook log was not kept: {e}")
    for path in ([] if clash else [step, snap]):  # a step folder first: sign-in copies
        try:
            if os.path.lexists(path):
                machine.clear_step_dir(path)
        except UsageError as e:
            cleanup.append(str(e))
    try:
        leftovers(cfg, item_id, cleanup)
    except Exception as e:
        cleanup.append(f"the leftovers of dead children were not cleared: {type(e).__name__}: {e}")
    result = {**result, "head": sha, "start": began, "end": _utc(), "run_folder": str(run_dir), "cleanup": cleanup}
    finish(cfg, item_id, result)
    return result
