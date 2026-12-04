"""`wb review-pr <repo-key> <number>`: a read-only review of a pull request of another user (wb/README.md).

It is not an item of the stage machine: its folder is <state.home>/pr-reviews/<key>-<n>/, with no state.json
and no tracker item, so no wb command that pushes or merges can reach it. The pull request is read with no
token: an anonymous GET of the API and an https fetch of only pull/<n>/head and the base, with an empty
credential helper, no askpass, no ~/.netrc and no global or system git config. No code of the pull request runs: the 2 steps read it on runners with no shell,
and the draft holds both replies for the owner, who posts the comment by hand. wb writes nothing to GitHub.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from runner import ROOT, UsageError, adapters, config
from runner.step import _utc, run_step
from wb import guard, intake, machine, pages, push, run, state

FOLDER = "pr-reviews"  # in the state home; wb/pages.py skips it
KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")  # no "_": the wrap of a Codex step takes only these work folders
NUMBER = re.compile(r"[1-9][0-9]{0,8}")  # as `wb record pr --number`
SHA40 = re.compile(r"[0-9a-f]{40}")
ROLES = {"reviewer": "pr-review.md", "second-reviewer": "pr-code-review.md"}
RUNNER_KEYS = {"reviewer": "reviewer", "second-reviewer": "second_reviewer"}
READ_TOOLS = {"Read", "Grep", "Glob"}


class Stop(Exception):
    """The review stops: `WB: REVIEW-PR STOP`, exit 1."""


def check_runner(cfg: dict, name) -> None:
    """A usage error unless the runner has no shell and no write: claude with Read, Grep and Glob at most and no
    setting source (a project source would load the hooks of the pull request), or codex read-only; and a read
    wrap. An injected command could send the token of the step."""
    if not isinstance(name, str):
        raise UsageError("review-pr: each runner of [review_pr] must name a [runners.<name>] table")
    table = config.runner_config(cfg, name)
    adapters.get(table["adapter"]).validate(name, table)
    if table["adapter"] == "claude":
        wider = sorted(set(table.get("allowed_tools") or []) - READ_TOOLS)
        why = (f"the tools {', '.join(wider)} go beyond Read, Grep and Glob" if wider
               else "setting_sources must be empty" if table.get("setting_sources") else None)
    elif table["adapter"] == "codex":
        why = None if table.get("sandbox") == "read-only" else "the sandbox must be read-only"
    else:
        why = f"the adapter {table['adapter']} is not claude or codex"
    if why is None and (table.get("wrap") or [])[1:2] != ["read"]:
        why = "the wrap must be a read wrap: [<wrapper>, \"read\", ...]"
    if why:
        raise UsageError(f"review-pr: runner {name}: {why}")


def check(cfg: dict, key: str, number: str) -> dict:
    """The usage checks before any lock, call or clone; the fields of the review."""
    if not KEY.fullmatch(key):
        raise UsageError(f"review-pr: bad repository key {key!r}: letters, digits and - only")
    if not NUMBER.fullmatch(number):
        raise UsageError(f"review-pr: bad pull request number {number!r}: 1 to 9 digits with no leading 0")
    known = intake.repos(cfg)
    if key not in known:
        raise UsageError(f"review-pr: unknown repository {key!r}: the config [repos] names {', '.join(known) or 'none'}")
    owner, name = push.repo(None, known[key])
    table = cfg.get("review_pr")
    if not isinstance(table, dict):
        raise UsageError("review-pr: the config has no [review_pr] table")
    runners = {}
    for role, k in RUNNER_KEYS.items():
        check_runner(cfg, table.get(k))
        runners[role] = table[k]
    home = state.home(cfg)
    if (home / FOLDER / "state.json").exists() or state.exists(cfg, f"pr-{key}-{number}"):
        raise UsageError(f"review-pr: an item pr-reviews or pr-{key}-{number} exists: its folder is the review's")
    folder = intake.work_home(cfg) / f"pr-{key}-{number}"
    for path in sorted(home.glob("*/state.json")) if home.is_dir() else []:
        try:
            st = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        work = st.get("work") if isinstance(st, dict) else None
        if isinstance(work, dict) and isinstance(work.get("folder"), str) and Path(work["folder"]) == folder:
            raise UsageError(f"review-pr: the item {path.parent.name} owns the work folder {folder}")
    return {"key": key, "n": int(number), "owner": owner, "name": name, "runners": runners,
            "dir": home / FOLDER / f"{key}-{number}", "folder": folder, "url": f"{push.GITHUB}/{owner}/{name}.git"}


def read_pr(r: dict) -> dict:
    """The pull request from the API, with no token; a pull request that is not open stops."""
    req = urllib.request.Request(f"{push.API}/repos/{r['owner']}/{r['name']}/pulls/{r['n']}", headers={
        "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(req, timeout=60) as f:
            pr = json.loads(f.read())
    except urllib.error.HTTPError as e:
        raise Stop(f"the API gave {e.code} for the pull request: a private repository, a rate limit or no such"
                   " pull request") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Stop(f"the API call failed: {type(e).__name__}") from None
    head, base = (pr.get(k) if isinstance(pr, dict) else None for k in ("head", "base"))
    head, base = (x if isinstance(x, dict) else {} for x in (head, base))
    if not (isinstance(head.get("sha"), str) and SHA40.fullmatch(head["sha"])
            and isinstance(base.get("ref"), str) and adapters.SAFE_VALUE.fullmatch(base["ref"])):
        raise Stop("the API reply has no head sha or no base branch")
    if pr.get("state") != "open":
        raise Stop(f"the pull request is not open (state {pr.get('state')!r})")
    return pr


def _env() -> dict:
    """No token: no GIT_* or askpass variable of the caller, no stored credential, no ~/.netrc (HOME is the null
    device) and no global or system config (url.*.insteadOf would move the fetch; a filter that the
    .gitattributes of the pull request selects would run its code), and no global or system attributes. Each git
    call of review-pr has it, the guard's too."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "SSH_ASKPASS"}
    return {**env, "HOME": os.devnull, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_ATTR_NOSYSTEM": "1", "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": "core.attributesFile", "GIT_CONFIG_VALUE_1": os.devnull}


def _git(folder, *args: str) -> str:
    try:
        r = subprocess.run([*guard.GIT, *args], cwd=folder, env=_env(), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Stop(f"git {args[0]} did not run: {type(e).__name__}") from None
    if r.returncode != 0:
        raise Stop(f"git {args[0]} failed: {' '.join(r.stderr.split())[-400:]}")
    return r.stdout


def checkout(r: dict, pr: dict) -> str:
    """Fetch only pull/<n>/head and the base into a new or the existing folder, check out the API head detached;
    the merge base."""
    folder, sha, base = r["folder"], pr["head"]["sha"], pr["base"]["ref"]
    if not folder.exists():
        folder.parent.mkdir(parents=True, exist_ok=True)
        _git(folder.parent, "init", "-q", str(folder))
        _git(folder, "remote", "add", "origin", r["url"])
    unsafe = guard.check_git(folder, _env())
    if unsafe:
        raise Stop(unsafe)
    origin = _git(folder, "config", "--get", "remote.origin.url").strip()
    if origin != r["url"]:
        raise Stop(f"the work folder {folder} has the origin {origin}, not {r['url']}; delete it by hand")
    _git(folder, "fetch", "-q", "--no-tags", "origin", f"+refs/pull/{r['n']}/head:refs/remotes/pr/{r['n']}",
         f"+refs/heads/{base}:refs/remotes/origin/{base}")
    fetched = _git(folder, "rev-parse", f"refs/remotes/pr/{r['n']}").strip()
    if fetched != sha:
        raise Stop(f"the head moved: the API gives {sha}, pull/{r['n']}/head is {fetched}")
    _git(folder, "checkout", "-q", "-f", "--detach", sha)
    _git(folder, "clean", "-q", "-fdx")
    return _git(folder, "merge-base", sha, f"refs/remotes/origin/{base}").strip()


def write_inputs(r: dict, pr: dict, merge_base: str) -> dict:
    """pr.json, pr.diff (merge base to head) and files.txt in the review folder."""
    sha, plain = pr["head"]["sha"], ("--no-color", "--no-ext-diff", "--no-textconv")
    files = {"pr.json": json.dumps(pr, indent=1) + "\n",
             "pr.diff": _git(r["folder"], "diff", *plain, merge_base, sha),
             "files.txt": _git(r["folder"], "diff", *plain, "--name-status", merge_base, sha)}
    paths = {}
    for name, text in files.items():
        paths[name] = r["dir"] / name
        paths[name].write_text(text, encoding="utf-8", newline="\n")
    return paths


def write_prompt(r: dict, pr: dict, merge_base: str, role: str, run_dir: Path, inputs: dict) -> Path:
    """The Inputs block, then the prompt of the role byte for byte; the inputs are copies in the step folder."""
    step = Path(f"{r['folder']}.step")
    if step.exists():
        machine.clear_step_dir(step)
    (step / "home").mkdir(parents=True)
    (step / "inputs").mkdir()
    copies = {name: machine._copy(str(p), step / "inputs" / name) for name, p in inputs.items()}
    lines = ["# Inputs", "",
             f"- Pull request: {r['owner']}/{r['name']}#{r['n']}",
             f"- Head: {pr['head']['sha']}",
             f"- Base: {pr['base']['ref']} (merge base {merge_base})",
             f"- Work folder: {r['folder']}",
             f"- Pull request data: {copies['pr.json']}",
             f"- Diff from the merge base to the head: {copies['pr.diff']}",
             f"- Changed files: {copies['files.txt']}"]
    prompt = run_dir / "prompt.md"
    prompt.write_bytes(("\n".join(lines) + "\n\n").encode("utf-8") + (ROOT / "prompts" / ROLES[role]).read_bytes())
    return prompt


def steps(cfg: dict, r: dict, pr: dict, merge_base: str, inputs: dict) -> list[dict]:
    """The reviewer, then the second reviewer, each with 1 retry; an UNAVAILABLE second review is not verified.
    Each step adds 1 entry to review.json; the step numbers go on from an earlier run. Returns (the last step of
    each role, each step of this run)."""
    log = r["dir"] / "review.json"
    entries = json.loads(log.read_text(encoding="utf-8")) if log.is_file() else []
    done, ran = [], []
    for role in ROLES:
        for attempt in (1, 2):
            n = len(entries) + 1
            run_dir = r["dir"] / "runs" / f"{n:03d}-{role}"
            run_dir.mkdir(parents=True, exist_ok=True)
            prompt = write_prompt(r, pr, merge_base, role, run_dir, inputs)
            c = run_step(r["folder"], prompt, float(cfg["steps"]["max_seconds"]), r["runners"][role], run_dir,
                         cfg=cfg)
            entry = {"n": n, "role": role, "runner": r["runners"][role], "run_folder": str(run_dir),
                     "head": pr["head"]["sha"], "status": c["status"], "last_line": c["last_line"],
                     "reason": c["reason"], "usd": c["usd"], "seconds": c["seconds"], "time": _utc()}
            entries.append(entry)
            ran.append(entry)
            state.write_json(log, entries)
            if c["status"] == "OK" or (role == "second-reviewer" and c["status"] == "UNAVAILABLE"):
                break
            if attempt == 2:
                raise Stop(f"the {role} step ended {c['status']} twice: {' '.join(str(c['reason']).split())}")
        done.append(entry)
    return done, ran


def reply_bytes(step: dict) -> bytes:
    """reply.txt byte for byte, else the final text that the adapter of the step reads in stdout.txt, as the
    pages read a review (a Codex step writes only its JSON events); empty when there is none."""
    path = Path(machine.reply_path(step))
    if path.name == "reply.txt":
        return path.read_bytes()
    return (pages.reply_text(step["run_folder"]) or "").encode("utf-8")


def write_draft(r: dict, pr: dict, merge_base: str, done: list[dict], ran: list[dict]) -> Path:
    """1 header (the pull request, the head, the base, the last lines, the dollars of each step of this run),
    then both replies byte for byte. wb reads only the last lines."""
    usd = [s["usd"] for s in ran]
    dollars = "unpriced" if "unpriced" in usd else f"${sum(u for u in usd if isinstance(u, (int, float))):.2f}"
    second = done[1]
    verdict = (second["last_line"] if second["status"] == "OK"
               else f"not verified: the second review did not run ({second['reason']})")
    header = ["# Draft review", "",
              f"- Pull request: {r['owner']}/{r['name']}#{r['n']}",
              f"- Head: {pr['head']['sha']}",
              f"- Base: {pr['base']['ref']} (merge base {merge_base})",
              f"- Reviewer: {done[0]['last_line']}",
              f"- Second reviewer: {verdict}",
              f"- Dollars: {dollars}", ""]
    data = ("\n".join(header) + "\n").encode("utf-8")
    for s in done:
        data += f"## Reply of the {s['role']} (step {s['n']})\n\n".encode("utf-8")
        data += reply_bytes(s) + b"\n\n"
    draft = r["dir"] / "draft-review.md"
    draft.write_bytes(data)
    return draft


def review(cfg: dict, r: dict) -> str:
    """The foreground run, under the lock of the review: the result line after DONE."""
    pr = read_pr(r)
    merge_base = checkout(r, pr)
    why = guard.scan({"work": {"folder": str(r["folder"])}, "remote": {"base_sha": merge_base}}, r["dir"],
                     git_env=_env())
    if why:  # the diff and the commit messages of the pull request; the owner reviews by hand
        raise Stop(why)
    inputs = write_inputs(r, pr, merge_base)
    done, ran = steps(cfg, r, pr, merge_base, inputs)
    return f"{pr['head']['sha']} - {write_draft(r, pr, merge_base, done, ran)}"


def main(cfg: dict, key: str, number: str, foreground: bool) -> int:
    r = check(cfg, key, number)
    name = f"{key}#{number}"
    lock = r["dir"] / "run.lock"
    if not foreground:
        if run.holder(lock) is not None:
            print(f"WB: REVIEW-PR BUSY {name}")
            return 0
        log = r["dir"] / "run.log"
        run.spawn([sys.executable, "-m", "wb", "review-pr", key, number, "--foreground"], log)
        print(f"WB: REVIEW-PR STARTED {name} - log {log}")
        return 0
    try:
        fd = run.take(lock)
    except run.Busy:
        print(f"WB: REVIEW-PR BUSY {name}")
        return 0
    try:
        line = review(cfg, r)
    except Stop as e:
        print(f"WB: REVIEW-PR STOP {name} - {e}")
        return 1
    finally:
        run.release(lock, fd)
    print(f"WB: REVIEW-PR DONE {name} {line}")
    return 0
