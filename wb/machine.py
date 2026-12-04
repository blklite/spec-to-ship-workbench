"""The stage machine: the prompt of each step, and `wb run-next`.

The prompt of a step is an Inputs block, then the stage prompt byte for byte.
Replies pass by path: the script reads only the status and the last line that
run_step gives, never a reply.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import string
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from runner import ROOT, UsageError, config
from runner.step import _utc, run_step
from wb import ado, baseline, events, guard, push, rework_repeat, spec_answer, spec_checks, state, third, tracker, usage

PROMPTS = {
    "spec-checker": "spec-check.md",
    "builder": "build.md",
    "reviewer": "review.md",
    "second-reviewer": "code-review.md",
    "rework": "rework.md",
}
DELTA_PROMPT = "spec-delta.md"  # the spec-checker step after a `change:` answer (wb/spec_answer.py)
STAGE_ROLES = {
    "spec-check": ("spec-checker",),
    "build": ("builder",),
    "review": ("second-reviewer", "reviewer"),  # the reviewer verifies the second review
    "rework": ("rework",),
}
# The 4 cases of "When the workbench stops and asks" (process/stages.md)
CASES = {
    1: "the budget is not sufficient",
    2: "a decision is outside the decision rights",
    3: "the action is a High tier action",
    4: "the checks stay red after the allowed rework rounds",
}
# The waits that only the owner clears at the host terminal (wb/README.md)
OWNER_WAITS = {1: "the budget stop", 3: "the High tier wait", 4: "the round limit"}
REWORK_LINE = re.compile(r"REVIEW: REWORK - ([0-9]+) blocking")
SHA40 = re.compile(r"[0-9a-f]{40}")
APPROVALS = ("merge", "live", "high", "tier-medium", "tier-high")
TIERS = ("Low", "Medium", "High")
CODE_REVIEW_LINE = re.compile(r"CODE-REVIEW: [0-9]+ findings \(([0-9]+) critical, ([0-9]+) high,"
                              r" [0-9]+ medium, [0-9]+ low\)")
SEVERITIES = ("critical", "high", "medium", "low")
GRADES = ("Certain", "Likely", "Unlikely", "Contrived")  # a parse contract: fixed in code, never in config
# The waits of the grade check of the reviewer reply (case 2): [review_grade] of the config
GRADE_TEXTS = {
    "no_second_line": "No grade line for the {total} second-review findings (step {step}).",
    "ungraded": "{count} Critical, High or blocking findings lack a grade.",
    "bad_grade": "{count} Critical, High or blocking findings are Unlikely or Contrived.",
    "count_mismatch": "The reviewer says {said} blocking; {count} lines qualify.",
    "count_off": "{total} second-review findings; {sum} counted, {lines} verify lines.",
}
VERIFY_LINE = re.compile(r"[0-9]{1,9}\. (?:Certain|Likely|Unlikely|Contrived|Not verified)"
                         r" \[(?:Critical|High|Medium|Low)\] \S+:[0-9]\S* - \S.*")
SECOND_LINE = re.compile(r"SECOND-REVIEW: ([0-9]{1,9}) findings \(([0-9]{1,9}) certain, ([0-9]{1,9}) likely,"
                         r" ([0-9]{1,9}) unlikely, ([0-9]{1,9}) contrived, ([0-9]{1,9}) not verified\)")
GRADE_FIELDS = {"no_second_line": {"total", "step"}, "ungraded": {"count"}, "bad_grade": {"count"},
                "count_mismatch": {"said", "count"}, "count_off": {"total", "sum", "lines"}}
WB_TEST = ROOT / "scripts" / "wb-test.py"


def grade_texts(cfg: dict) -> dict:
    """The [review_grade] texts, the code default for each key not set; a bad value is a usage error."""
    conf = cfg.get("review_grade", {})
    if not isinstance(conf, dict):  # a table of another type: each key is bad
        conf = dict.fromkeys(GRADE_TEXTS)
    out = {}
    for key, default in GRADE_TEXTS.items():
        value = conf.get(key, default)
        if not (isinstance(value, str) and value.strip() and "\n" not in value and "\r" not in value
                and _int_fields(value) == GRADE_FIELDS[key]):
            raise UsageError(f"the config key review_grade.{key} must be 1 line of text:"
                             " see config/workbench.example.toml")
        out[key] = value
    return out


def _int_fields(value: str) -> set | None:
    """The names of the fields of value, or None when it does not format with an int for each: each field of a
    grade text is an int at the wait, so `{count:d}` is good and `{count:s}` is not."""
    try:
        names = {name for _, name, _, _ in string.Formatter().parse(value) if name is not None}
        value.format(**dict.fromkeys(names, 1))
    except (ValueError, KeyError, IndexError, AttributeError, TypeError):
        return None
    return names


def reply_path(step: dict) -> str:
    """reply.txt, the text of each turn, else stdout.txt: another adapter, or a run folder from before reply.txt."""
    run = Path(step["run_folder"])
    return str(run / "reply.txt") if (run / "reply.txt").is_file() else str(run / "stdout.txt")


# The verdict of a step whose reply a later step needs
DONE_VERDICTS = {"spec-check": "GO", "build": "READY", "rework": "DONE"}


def _ok_steps(st: dict, stage: str) -> list[dict]:
    return [s for s in st["steps"] if s["stage"] == stage and s.get("outcome")
            and s["outcome"]["verdict"] == DONE_VERDICTS.get(stage, s["outcome"]["verdict"])]


def _since(st: dict) -> int:
    """The number of the last done build or rework step, else 0."""
    return max([s[-1]["n"] for s in (_ok_steps(st, "build"), _ok_steps(st, "rework")) if s] or [0])


def second_review(st: dict) -> dict | None:
    """The last second-reviewer step with an outcome after the last build or rework, else None."""
    return next((s for s in reversed(st["steps"]) if s["role"] == "second-reviewer" and s.get("outcome")
                 and s["n"] > _since(st)), None)


def inputs(st: dict, role: str) -> list[dict]:
    """The earlier steps whose replies the step of `role` needs. A blocked step
    is no input: the step after an answer gets the replies of the step before it."""
    last = {stage: (_ok_steps(st, stage) or [None])[-1] for stage in DONE_VERDICTS}
    if role == "builder":  # any verdict: a wording answer goes to build after QUESTIONS
        return [s for s in st["steps"] if s["stage"] == "spec-check" and s.get("outcome")][-1:]
    delta = st["records"].get("spec_delta")
    if role == "spec-checker" and delta:
        return [s for s in st["steps"] if s["n"] == delta["step"]]
    if role in ("reviewer", "second-reviewer"):
        build, rework = last["build"], last["rework"]
        second = [second_review(st)] if role == "reviewer" else []  # the reviewer verifies its findings
        return [s for s in [build, rework] if s and (s is build or not build or s["n"] > build["n"])] + [
            s for s in second if s]
    if role == "rework":
        return [s for s in _ok_steps(st, "review") if s["n"] > _since(st)]
    return []


def _writable(func, path, _) -> None:
    """The callback of the step folder delete when it is not POSIX: u+rwx, then again. Its full paths and its
    inner rmtree have the limits of PATH_MAX and of the open files, so POSIX takes clear_step_dir's tools.
    No symlink is followed: os.chmod would follow one, so the lstat and the islink check each path."""
    parent = os.path.dirname(path)
    os.chmod(parent, os.stat(parent).st_mode | 0o700)
    if not os.path.lexists(path):  # the outer rmtree can retry a folder that the callback removed
        return
    if not stat.S_ISDIR(os.lstat(path).st_mode):
        func(path)
        return
    os.chmod(path, 0o700)
    for root, dirs, _ in os.walk(path):  # os.walk enters no symlink, but lists one in dirs
        for d in dirs:
            if not os.path.islink(os.path.join(root, d)):
                os.chmod(os.path.join(root, d), 0o700)
    shutil.rmtree(path)


def clear_step_dir(folder: Path) -> None:
    """A step can leave a folder with no write bit in its home (a go module cache), or with no bits, at any depth.
    On POSIX chmod -R and rm -rf walk with no path or depth limit and follow no symlink. A folder that stays
    stops the step: the error names it."""
    why = []
    if os.name == "posix":
        for args in (["chmod", "-R", "u+rwx", "--", str(folder)], ["rm", "-rf", "--", str(folder)]):
            try:
                why.append(subprocess.run(args, capture_output=True, text=True, errors="replace").stderr.strip())
            except OSError as e:  # a tool that is not on PATH: rm still runs after chmod
                why.append(str(e))
    else:  # onexc is new in Python 3.12, and onerror is deprecated there
        try:
            shutil.rmtree(folder, **{"onexc" if sys.version_info >= (3, 12) else "onerror": _writable})
        except OSError as e:
            why.append(str(e))
    if os.path.lexists(folder):
        raise UsageError(" ".join([f"cannot delete the step folder {folder}.", *filter(None, why)]))


def step_dir(st: dict) -> Path:
    """The folder beside the work folder that a wrapped step gets: `home` (the
    step home) and `inputs` (copies of its inputs); scripts/wrap-step.sh binds it."""
    folder = Path(st["work"]["folder"])
    return folder.with_name(folder.name + ".step")


def drop_review_token(st: dict) -> str | None:
    """The wrapper cannot delete the review token of its step after a KILL (a
    timeout) or a reboot: delete it here. No symlink that the step made is
    followed, and a missing file is no error. None, or why the token can stay
    (a failed delete, a token folder that is a symlink): it must not stop the run."""
    folder = step_dir(st)
    try:
        for part in ("home", ".config", "workbench"):
            folder = folder / part
            if folder.is_symlink():  # a step that moved its token folder away: the path only, never a value
                return f"{folder} is a symlink, which the delete does not follow"
            if not folder.is_dir():
                return None
            folder.chmod(folder.stat().st_mode | 0o700)  # a step can take the bits of its own folder away
        token = folder / "review-token"
        if token.is_symlink() or not token.is_dir():  # a folder there goes with the step folder of the next step
            token.unlink(missing_ok=True)
    except OSError as e:  # the text of an OSError holds a path, never the content of a file
        return str(e)
    return None


def note_review_token(st: dict, n: int) -> None:
    why = drop_review_token(st)
    line = f"step {n}: the review token was not deleted: {why}"
    if why and line not in st["not_verified"]:  # a refused recovery runs again at each run-next
        st["not_verified"].append(line)


def _copy(src: str, dst: Path) -> str:
    shutil.copyfile(src, dst)
    return str(dst)


STEP_NOTES = (
    "- Step note: the `claude` here is a same-model self-review and needs no review token; the `cat` of"
    " `review-token` fails by design.",
    "- Step note: no step holds the denylist: run `scripts/secret-scan.sh` without it (the main session runs it"
    " with the list at the gate); that is no reason to stop.",
    "- Step note: READY needs the SELF-CHECK line.",
)


def write_prompt(st: dict, role: str, run_dir: Path, inputs_dir: Path | None = None, notes: bool = False) -> Path:
    """inputs_dir: for a wrapped step, which sees no state home, the inputs are
    copied there and the Inputs block names the copies. notes: a build on
    option_runner or low_runner, whose Inputs block ends with STEP_NOTES."""
    spec, answers = st["spec"]["path"], list(st["answers"])
    replies = [(s, reply_path(s)) for s in inputs(st, role)]
    earlier_reviews, earlier_reworks = (rework_repeat.earlier_rounds(st, _since(st))
                                        if role == "rework" else ([], []))
    earlier = [(k, s, reply_path(s)) for k, s in earlier_reviews]
    delta = st["records"].get("spec_delta") if role == "spec-checker" else None
    diffs = [delta["diff"]] if delta else []
    if inputs_dir is not None:
        spec = _copy(spec, inputs_dir / "spec.md")
        diffs = [_copy(d, inputs_dir / "spec.diff") for d in diffs]
        replies = [(s, _copy(p, inputs_dir / f"reply-{s['n']:03d}-{s['role']}.txt")) for s, p in replies]
        earlier = [(k, s, _copy(p, inputs_dir / f"reply-{s['n']:03d}-{s['role']}.txt")) for k, s, p in earlier]
        answers = [_copy(a, inputs_dir / f"answer-{k:03d}.md") for k, a in enumerate(answers, 1)]
    lines = ["# Inputs", "",
             f"- Item: {st['id']}",
             f"- Spec: {spec}",
             f"- Work folder: {st['work']['folder']}",
             f"- Branch: {st['work']['branch']}",
             f"- Base: {st['work']['base']}"]
    lines += [f"- Reply of step {s['n']} ({s['role']}): {p}" for s, p in replies]
    lines += [f"- Earlier review {k}: reply of step {s['n']} ({s['role']}): {p}" for k, s, p in earlier]
    lines += [f"- Earlier rework {r}: commits {hb}..{ha}" for r, hb, ha in earlier_reworks]
    if role == "rework":
        lines += list(st["records"].get("repeats") or ())
    lines += [f"- Spec diff: {d}" for d in diffs]
    lines += [f"- Owner answer: {a}" for a in answers]
    if role == "builder":  # the fallback build that did not finish: its work stays, unless it was interrupted
        lines += [f"- Fallback: step {s['n']} on {s['runner']} did not finish the build: {s['fallback']}"
                  for s in st["steps"] if s.get("fallback")]
    if role in ("builder", "rework"):  # a wrapped step sees its inputs and its step home, never the run folder
        if inputs_dir is not None:  # the wrapper binds the `pwd -P` path of the step folder
            wrapper = Path(_copy(str(WB_TEST), inputs_dir / WB_TEST.name)).resolve()
            logs = step_dir(st).resolve() / "home" / "test-logs"
        else:
            wrapper, logs = WB_TEST, Path(run_dir) / "test-logs"
        lines.append(f"- Test wrapper: python3 {shlex.quote(str(wrapper))} --log-dir {shlex.quote(str(logs))}"
                     " [pytest args]")
    lines += STEP_NOTES if notes else ()
    prompt = Path(run_dir) / "prompt.md"
    prompt.write_bytes(("\n".join(lines) + "\n\n").encode("utf-8")
                       + (ROOT / "prompts" / (DELTA_PROMPT if delta else PROMPTS[role])).read_bytes())
    return prompt


def outcome(st: dict, role: str, line: str | None) -> dict | None:
    """The verdict of a step with status OK, or None when its last line does
    not fit this item (another item id, a count of 0 blocking)."""
    line = line or ""
    if role == "spec-checker":
        if line == f"SPEC-CHECK {st['id']}: GO":
            return {"verdict": "GO"}
        if re.fullmatch(rf"SPEC-CHECK {re.escape(st['id'])}: QUESTIONS - .+ questions", line):
            return {"verdict": "QUESTIONS"}
    elif role == "builder":
        for verdict in ("READY", "BLOCKED"):
            if line.startswith(f"BUILD: {verdict} "):
                return {"verdict": verdict}
    elif role == "reviewer":
        if line == "REVIEW: CLOSE":
            return {"verdict": "CLOSE", "blocking": 0}
        m = REWORK_LINE.fullmatch(line)
        if m and int(m.group(1)) > 0:  # REWORK with 0 blocking contradicts itself: never a pass
            return {"verdict": "REWORK", "blocking": int(m.group(1))}
    elif role == "second-reviewer":
        m = CODE_REVIEW_LINE.fullmatch(line)
        if m:  # its critical and high findings: a record; only the reviewer's verified count blocks (advance)
            return {"verdict": "CODE-REVIEW", "blocking": int(m.group(1)) + int(m.group(2))}
    elif role == "rework":
        if line == "REWORK: DONE":
            return {"verdict": "DONE"}
        if line.startswith("REWORK: BLOCKED - "):
            return {"verdict": "BLOCKED"}
    return None


def head(folder) -> str | None:
    r = subprocess.run([*guard.GIT, "rev-parse", "HEAD"], cwd=folder, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def check_work_tree(folder: str) -> None:
    """The work folder must be the top of a git work tree; it is made before the first step."""
    try:
        r = subprocess.run([*guard.GIT, "rev-parse", "--show-toplevel"], cwd=folder, capture_output=True, text=True)
    except OSError:
        r = None
    if r is None or r.returncode != 0 or Path(r.stdout.strip()).resolve() != Path(folder).resolve():
        raise UsageError(f"the work folder is not the top of a git work tree: {folder}")


def message(cfg: dict, q: dict) -> str:
    """The comment of a wait: the case, the question, the run folder; at most messages.max_chars."""
    limit = cfg["messages"]["max_chars"]
    tail = f" Run folder: {q['run_folder']}" if q.get("run_folder") else ""
    text = f"Waiting for the owner, case {q['case']} ({CASES[q['case']]}): {' '.join(q['text'].split())}"
    room = limit - len(tail)
    if len(text) > room:
        text = text[:max(room - 3, 0)] + "..."
    return (text + tail)[:limit]


def wait(cfg: dict, tr, st: dict, case: int, text: str, run_folder: str | None = None, **extra) -> None:
    ask(st, case, text, run_folder, **extra)
    state.save(cfg, st)  # first: an observer of the wait reads the waiting state
    tell(cfg, tr, st)


def ask(st: dict, case: int, text: str, run_folder: str | None = None, **extra) -> None:
    """The state part of a wait."""
    st.update(status="waiting", retried=False,
              question={"case": case, "text": text, "run_folder": run_folder, "since": _utc(), **extra})


def tell(cfg: dict, tr, st: dict) -> None:
    """The tracker part of a wait: the waiting state and the comment of the question."""
    q = st["question"]
    events.append(cfg, "wait", st["id"], case=q["case"], text=q["text"], key=events.key(q["case"], q["text"]))
    tr.set_state(st["id"], cfg["owner"]["waiting_state"])
    tr.comment(st["id"], message(cfg, q))
    if st["stage"] != "delivery" or q["case"] == 1:  # the case 2 waits of wb deliver make no ADO call
        ado.sync(cfg, st["id"], "wait")


def _note_missing_spec(cfg: dict, st: dict, why: str) -> None:
    """1 NOTE for each review round: the marker names the build or rework step under review, so a later round
    notes a missing spec again."""
    item_id = st["id"]
    step = max((s["n"] for s in st["steps"] if s.get("role") in ("builder", "rework")), default=0)
    log = state.item_dir(cfg, item_id) / "run.log"
    marker = f"NOTE: item {item_id} step {step}: cannot read spec"
    try:
        if log.is_file() and marker in log.read_text(encoding="utf-8", errors="replace"):
            return
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as f:
            f.write(f"{marker} ({' '.join(why.split())}); running only the reviewer\n")
    except OSError:
        pass


def roles_of(st: dict, cfg: dict | None = None) -> tuple:
    roles = STAGE_ROLES[st["stage"]]
    if st["stage"] != "review" or st["tier"] != "Low":
        return roles
    asks, err = spec_checks.file_asks_second_review((st.get("spec") or {}).get("path"))
    if err and cfg is not None:
        _note_missing_spec(cfg, st, err)
    return roles if asks else ("reviewer",)


def next_role(st: dict, cfg: dict | None = None) -> str | None:
    return next((r for r in roles_of(st, cfg) if r not in st["review_pass"]), None)


TRIAL_TIERS = ("Low", "Medium")  # the tiers of the builder trial; High stays on the role map
TRIAL_LOCK = "trial.flock"  # in the state home: 1 admission to a capped builder trial at a time


def small_runner(personas: dict) -> tuple:
    """(small_runner, small_runner_items) of [roles.builder]; None for a key that is not set."""
    entry = (personas.get("roles") or {}).get("builder") or {}
    return entry.get("small_runner"), entry.get("small_runner_items")


def builds(st: dict) -> list:
    """The runner of each builder step of the item, the open step too."""
    return [s.get("runner") for s in [*st["steps"], st.get("open_step") or {}] if s.get("role") == "builder"]


def trial_stop(items: list[dict]) -> str | None:
    """The stop rule of the builder trial that its items meet, or None."""
    if sum(it.get("rounds_used") or 0 for it in items) >= 4:
        return "4 or more rework rounds over the trial items"
    for it in items:
        limit = (it.get("limits") or {}).get("rounds") or 0
        if 1 <= limit <= (it.get("rounds_used") or 0):  # a limit of 0 never stops the trial
            return f"item {it['id']} used all its rework rounds"
    return None


def _states(cfg: dict) -> list[dict]:
    """The states of the state home; an unreadable state is left out, as on the pages."""
    out = []
    for folder in sorted(p for p in state.home(cfg).glob("*") if p.is_dir()):
        try:
            out.append(state.load(cfg, folder.name))
        except UsageError:
            continue
    return out


def trial_state(items: list[dict], cap: int, item_id: str) -> str:
    """stopped by trial_stop, full when the trial items other than item_id reach cap, else open."""
    if trial_stop(items):
        return "stopped"
    return "full" if sum(st["id"] != item_id for st in items) >= cap else "open"


def trial(cfg: dict, personas: dict, item_id: str) -> str:
    """open, full (the trial items other than item_id reach small_runner_items) or stopped; with no
    small_runner_items there is no cap and no stop."""
    small, cap = small_runner(personas)
    if cap is None:
        return "open"
    return trial_state([st for st in _states(cfg) if small in builds(st)], cap, item_id)


def low_runner(personas: dict) -> tuple:
    """(low_runner, low_runner_items) of [roles.builder]; None for a key that is not set."""
    entry = (personas.get("roles") or {}).get("builder") or {}
    return entry.get("low_runner"), entry.get("low_runner_items")


def low_trial(cfg: dict, personas: dict, item_id: str) -> str:
    """trial() for the Codex trial: its items are the items whose first build, done or open, ran on low_runner."""
    low, cap = low_runner(personas)
    if cap is None:
        return "open"
    return trial_state([st for st in _states(cfg) if builds(st)[:1] == [low]], cap, item_id)


CODEX_CAP = 1  # the open builds on runners of adapter codex at once: the second reviewer shares the account


def codex_admits(cfg: dict) -> bool:
    """Whether a first build may go to low_runner now: no runner of adapter codex has a quota stop, and they hold
    fewer than CODEX_CAP open builds in total."""
    codex = [n for n, t in (cfg.get("runners") or {}).items() if isinstance(t, dict) and t.get("adapter") == "codex"]
    return not any(quota_until(cfg, r) for r in codex) and sum(open_builds(cfg, r) for r in codex) < CODEX_CAP


OPTION_CAP = 3  # the open builds on option_runner at once


def option_runner(personas: dict) -> tuple:
    """(option_runner, option_tiers) of [roles.builder]; None for no option_runner."""
    entry = (personas.get("roles") or {}).get("builder") or {}
    return entry.get("option_runner"), tuple(entry.get("option_tiers", config.OPTION_TIERS))


def fallback_runners(personas: dict) -> tuple:
    """The runners whose first build falls back to the role map and gets the step notes: option_runner, low_runner."""
    return tuple(r for r in (option_runner(personas)[0], low_runner(personas)[0]) if r)


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def quota_file(cfg: dict, runner: str) -> Path:
    return state.home(cfg) / f"quota-{runner}.json"


def quota_until(cfg: dict, runner: str) -> dt.datetime | None:
    """The end of the quota stop of runner while it lasts, else None; an unreadable file is no stop."""
    try:
        until = dt.datetime.fromisoformat(json.loads(quota_file(cfg, runner).read_text(encoding="utf-8"))["until"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    until = until if until.tzinfo else until.replace(tzinfo=dt.timezone.utc)
    return until if utc_now() < until else None


def stop_quota(cfg: dict, runner: str, c: dict) -> None:
    """The quota file of runner after a step's quota stop: until its quota_resets_at, else the end plus 2 hours. A
    failed write is no stop: the next first build there stops on quota and falls back."""
    until = c.get("quota_resets_at")
    if not until:
        end = dt.datetime.fromisoformat(c["end"]) if c.get("end") else utc_now()
        until = _utc(end + dt.timedelta(hours=2))
    try:  # a reader never sees half a file: 1 unique temporary file for each write, then a rename
        state.write_json(quota_file(cfg, runner), {"until": until})
    except OSError:
        pass


def open_builds(cfg: dict, runner: str) -> int:
    """The items of the state home whose open step is a build on runner; an unreadable state is left out."""
    n = 0
    for folder in sorted(p for p in state.home(cfg).glob("*") if p.is_dir()):
        try:
            o = state.load(cfg, folder.name).get("open_step") or {}
        except UsageError:
            continue
        n += o.get("role") == "builder" and o.get("runner") == runner
    return n


def option_admits(cfg: dict, option: str | None, runner: str) -> bool:
    """Whether runner may take a first build now: the only place of the limits of option_runner, a quota stop and
    OPTION_CAP open builds, for each branch of the choice that names it; another runner has no such limit."""
    return runner != option or (quota_until(cfg, option) is None and open_builds(cfg, option) < OPTION_CAP)


def builder_runner(cfg: dict, personas: dict, st: dict, role: str) -> str:
    """The runner of a step of role: the role map for each build after a fallback (fallback_runners), even when
    small_runner names the same runner; else small_runner for each build of an item already on it. A first build: on
    option_runner for its tiers while it has no quota stop and fewer than OPTION_CAP open builds; else small_runner
    for a Small item of a trial tier while the trial is open, and while option_runner's limits admit it when both
    name 1 runner; else the role map, as for each later build. Before option_runner: low_runner for a Low item while
    the Codex trial is open and codex_admits. For a role other than builder: tier_runners[st["tier"]] when set in
    [roles.<role>], else the role map."""
    if role == "builder":
        small, _ = small_runner(personas)
        option, tiers = option_runner(personas)
        low, _ = low_runner(personas)
        done = builds(st)
        if any(s.get("role") == "builder" and s.get("fallback") for s in st["steps"]):
            return config.role_runner(personas, role)
        if small and small in done:
            return small
        if (low and not done and st["tier"] == "Low" and codex_admits(cfg)
                and low_trial(cfg, personas, st["id"]) == "open"):
            return low
        if not done and option and st["tier"] in tiers and option_admits(cfg, option, option):
            return option
        if (small and not done and st["size"] == "Small" and st["tier"] in TRIAL_TIERS
                and option_admits(cfg, option, small) and trial(cfg, personas, st["id"]) == "open"):
            return small
        return config.role_runner(personas, role)
    entry = (personas.get("roles") or {}).get(role)
    tier_runners = entry.get("tier_runners") if isinstance(entry, dict) else None
    if isinstance(tier_runners, dict) and st.get("tier") in tier_runners:
        return tier_runners[st["tier"]]
    return config.role_runner(personas, role)


@contextmanager
def trial_lock(cfg: dict):
    """An exclusive OS lock on trial.flock of the state home, from the trial check of a builder step to the save
    of its open step, so that 2 first builds at cap - 1 give 1 trial item; it waits for another holder, and the
    file stays. An OSError is a usage error."""
    path = state.home(cfg) / TRIAL_LOCK
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        raise UsageError(f"cannot lock the builder trial: {e}") from e
    try:
        try:
            state.lock_fd(fd)
        except OSError as e:
            raise UsageError(f"cannot lock the builder trial: {e}") from e
        try:
            yield
        finally:
            state.unlock_fd(fd)
    finally:
        os.close(fd)  # on POSIX the close ends the flock


def _over(spent, limit, percent) -> bool:
    return spent * 100 >= percent * limit


def time_left(st: dict) -> float:
    return st["limits"]["hours"] * 3600 - st["seconds"]


def step_timeout(cfg: dict, st: dict) -> float:
    return min(float(cfg["steps"]["max_seconds"]), time_left(st))


def budget_stop(cfg: dict, st: dict) -> str | None:
    """The reason to wait (case 1) before a step, or None."""
    p, lim = cfg["budget"]["stop_percent"], st["limits"]
    if _over(st["usd"], lim["usd"], p):
        return f"The item has spent ${st['usd']:.2f} of its ${lim['usd']:g} (the stop is at {p} percent)."
    if _over(st["seconds"], lim["hours"] * 3600, p) or time_left(st) <= 0:
        return (f"The item has used {st['seconds'] / 3600:.2f} of its {lim['hours']:g} hours"
                f" (the stop is at {p} percent).")
    return None


def budget_alerts(cfg: dict, tr, st: dict) -> None:
    """1 tracker comment the first time a limit reaches the alert share."""
    p, lim = cfg["budget"]["alert_percent"], st["limits"]
    for key, spent, limit, unit in (("usd", st["usd"], lim["usd"], "dollars"),
                                    ("time", st["seconds"] / 3600, lim["hours"], "hours"),
                                    ("rounds", st["rounds_used"], lim["rounds"], "rework rounds")):
        if key not in st["alerts"] and limit and _over(spent, limit, p):
            st["alerts"].append(key)
            events.append(cfg, "budget_alert", st["id"], limit=key)
            tr.comment(st["id"], f"Budget alert: {spent:.2f} of {limit:g} {unit} used, at or above {p} percent"
                                 " of the limit.")


def set_head(st: dict, step: dict, sha: str | None) -> None:
    step["head_after"] = sha
    for a in st["approvals"]:  # a later head voids a merge or live approval
        if a["kind"] != "high" and not a.get("void") and sha not in (None, a["head"]):
            a["void"] = _utc()


def run_one(cfg: dict, tr, st: dict, role: str, runner: str, opened=lambda: None, notes: bool = False,
            options: tuple = (), charge=None) -> dict:
    """Run 1 step of role on runner; opened() runs right after the save of the open step; notes: see write_prompt;
    options: option_runner and low_runner, whose fallback (fall_back) is set before the first save of the step;
    charge(step) adds the step to the totals just before the save of the finished step."""
    n = len(st["steps"]) + 1
    run_dir = state.item_dir(cfg, st["id"]) / "runs" / f"{n:03d}-{role}"
    run_dir.mkdir(parents=True, exist_ok=True)
    inputs_dir = None
    if config.runner_config(cfg, runner).get("wrap"):  # a new step home and inputs folder for each step
        if step_dir(st).exists():
            clear_step_dir(step_dir(st))
        (step_dir(st) / "home").mkdir(parents=True)
        inputs_dir = step_dir(st) / "inputs"
        inputs_dir.mkdir()
    prompt = write_prompt(st, role, run_dir, inputs_dir, notes)
    folder = st["work"]["folder"]
    tr.set_state(st["id"], "In Review" if st["stage"] == "spec-check" else "Executing")
    ado.sync(cfg, st["id"], "intake" if st["stage"] == "spec-check" else "build")
    before = head(folder)
    # the open step: a run that dies (a reboot) leaves it, and the next run-next ends it
    st["open_step"] = {"n": n, "stage": st["stage"], "role": role, "runner": runner, "run_folder": str(run_dir),
                       "head_before": before, "start": _utc()}
    state.save(cfg, st)
    events.append(cfg, "step_start", st["id"], step=n, stage=st["stage"], role=role, runner=runner)
    opened()
    if role == "builder":
        events.append(cfg, "build", st["id"])
    where = {"item": st["id"], "step": n, "adapter": config.runner_config(cfg, runner)["adapter"]}
    usage.sample(cfg, "step-start", **where)
    not_started = False
    try:
        c = run_step(folder, prompt, step_timeout(cfg, st), runner, run_dir, cfg=cfg)
    except UsageError:  # the step did not start: nothing to end after a reboot
        st["open_step"] = None
        not_started = True
        raise
    finally:
        note_review_token(st, n)
        state.save(cfg, st)
        if not_started:  # after the save that clears open_step: a failed save leaves the step to recover
            events.append(cfg, "step_end", st["id"], step=n, stage=st["stage"], role=role, runner=runner,
                          status="NOT_STARTED", seconds=0.0, usd=None)
    st["open_step"] = None
    if str(c.get("reason") or "").startswith("quota stop"):
        stop_quota(cfg, runner, c)
    step = {"n": n, "stage": st["stage"], "role": role, "runner": runner, "run_folder": str(run_dir),
            "status": c["status"], "last_line": c["last_line"], "reason": c["reason"],
            "usd": c["usd"], "seconds": c["seconds"],
            "tokens": {k: c.get(f"{k}_tokens") for k in ("input", "cache_read", "cache_write", "output")},
            "head_before": before, "head_after": None,
            "outcome": outcome(st, role, c["last_line"]) if c["status"] == "OK" else None}
    st["steps"].append(step)
    set_head(st, step, head(folder))
    fall_back(cfg, st, step, options)  # before the save: push_retry never takes a build that is not READY
    if charge is not None:
        charge(step)  # in the save of the step: a death after it can not lose the charge, a failed save adds none
    state.save(cfg, st)  # a death in the push after it must not reset a finished step, nor lose the totals
    # after the save that clears open_step: a death before it leaves the step to recover, which ends it
    reviewed = role in ("reviewer", "second-reviewer") and step["status"] == "OK" and step["outcome"]
    events.append(cfg, "step_end", st["id"], step=n, stage=st["stage"], role=role, runner=runner,
                  status=step["status"], seconds=step["seconds"], usd=step["usd"],
                  **(review_fields(role, step) if reviewed else {}))
    usage.sample(cfg, "step-end", **where)
    return step


def findings(role: str, step: dict) -> dict:
    """{"findings": the 4 counts} for the step_end event of a review: of the finding lines of the reviewer reply
    (gate.findings), else of the CODE-REVIEW last line; {} when the reply cannot be read, the line has another form
    or its counts do not add to the total. It never raises."""
    from wb import cli, gate  # here: both import this module
    try:
        if role == "reviewer":
            counts = gate.findings(step)
        else:
            line = (step.get("last_line") or "").strip()
            if not CODE_REVIEW_LINE.fullmatch(line):
                return {}
            counts = cli._review(line)
    except (OSError, ValueError):
        return {}
    return {"findings": {k: counts[k] for k in SEVERITIES}}


def review_fields(role: str, step: dict) -> dict:
    """findings(role, step), plus grades {certain, likely, unlikely, contrived, ungraded} of the head lines of the
    reply (ungraded: the total of findings minus the graded lines, at least 0) when there are findings and the
    reply can be read; the reviewer's adds second_review of its last SECOND-REVIEW line, when it has one."""
    out, lines = findings(role, step), _reply_lines(step)
    if not out or lines is None:
        return out
    heads = head_lines(lines)
    grades = {g.lower(): sum(1 for _, grade, _ in heads if grade == g) for g in GRADES}
    grades["ungraded"] = max(0, sum(out["findings"].values()) - sum(grades.values()))
    out["grades"] = grades
    counts = second_counts(lines) if role == "reviewer" else None
    if counts:
        out["second_review"] = dict(zip(("total", "certain", "likely", "unlikely", "contrived", "not_verified"),
                                        counts))
    return out


def _git(folder, *args: str, env=None) -> subprocess.CompletedProcess:
    return subprocess.run([*guard.GIT, *args], cwd=folder, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env)


def record_diff(st: dict) -> None:
    """records.diff at ready: the files and lines of base...pushed. A git error is recorded, never a wait;
    a binary file counts as 1 file and 0 lines."""
    base, pushed = (st.get("remote") or {}).get("base_sha"), st.get("pushed")
    rec = {"base": base, "head": pushed}
    if not (base and pushed):
        error = "no base sha or no pushed head"
    else:
        try:
            r = _git(st["work"]["folder"], "diff", "--numstat", f"{base}...{pushed}")
            error = None if r.returncode == 0 else " ".join(r.stderr.split()) or f"git diff exited {r.returncode}"
        except OSError as e:
            error = " ".join(str(e).split())
    if error is None:
        rows = [line.split("\t", 2) for line in r.stdout.splitlines() if line]
        rec.update(files=len(rows), added=sum(int(a) for a, _, _ in rows if a != "-"),
                   deleted=sum(int(d) for _, d, _ in rows if d != "-"))
    else:
        rec["error"] = error[:200]
    rec["time"] = _utc()
    st["records"]["diff"] = rec


def remember_remote(cfg: dict, st: dict) -> str | None:
    """The base commit and the origin URL, read before the first step: a later
    step can rewrite the .git of the work folder, so the scan and the push use
    only these. None, or why the item waits before any step."""
    if st.get("remote"):
        return None
    folder = st["work"]["folder"]
    sha = _git(folder, "rev-parse", "--verify", "-q", f"origin/{st['work']['base']}^{{commit}}")
    url = _git(folder, "remote", "get-url", "origin")
    if sha.returncode != 0 or url.returncode != 0:
        return (f"The work folder has no origin or no origin/{st['work']['base']}: the base of the scan and the"
                " target of the push are not known.")
    st["remote"] = {"base_sha": sha.stdout.strip(), "url": url.stdout.strip()}
    state.save(cfg, st)
    return None


def recover(cfg: dict, tr, st: dict, options: tuple = ()) -> None:
    """The open step of a run that died ends FAILED (interrupted): the work
    folder goes back to its head before the step, and the retry rule applies
    (or the fallback of a build on a runner of options)."""
    o = st.get("open_step")
    if not o:
        return
    note_review_token(st, o["n"])  # first: a check below can stop run-next
    state.save(cfg, st)
    folder = st["work"]["folder"]
    unsafe = guard.check_git(folder)
    if unsafe:
        raise UsageError(f"cannot reset the work folder after an interrupted step: {unsafe}")
    if o["head_before"]:
        for args in (("reset", "-q", "--hard", o["head_before"]), ("clean", "-q", "-fd")):
            r = _git(folder, *args)
            if r.returncode != 0:
                raise UsageError(f"cannot reset the work folder after an interrupted step: {r.stderr.strip()}")
    step = {"n": o["n"], "stage": o["stage"], "role": o["role"], "runner": o["runner"],
            "run_folder": o["run_folder"], "status": "FAILED", "last_line": None, "reason": "interrupted",
            "usd": None, "seconds": 0.0, "tokens": {k: None for k in ("input", "cache_read", "cache_write", "output")},
            "head_before": o["head_before"], "head_after": None, "outcome": None}
    st["steps"].append(step)
    st["open_step"] = None
    set_head(st, step, head(folder))
    st["not_verified"].append(f"step {o['n']}: interrupted: its dollars and time are not known")
    if not fall_back(cfg, st, step, options):
        advance(cfg, tr, st, o["role"], step)
    state.save(cfg, st)
    # after the save that clears open_step: a death before it leaves the step to the next recover
    events.append(cfg, "step_end", st["id"], step=o["n"], stage=o["stage"], role=o["role"], runner=o["runner"],
                  status="INTERRUPTED", seconds=step["seconds"], usd=step["usd"])


def guard_stop(cfg: dict, st: dict, what: str, extra: list[str] = ()) -> str | None:
    try:  # a set baseline is checked at each scan: a bad one waits, as a scan that can not run
        entries = baseline.load(cfg)
    except baseline.BaselineError as e:
        return f"Before {what}, the secret guard did not run: {e}."
    # no baseline: the call of before (a spy of the tests takes no baseline)
    why = guard.scan(st, state.item_dir(cfg, st["id"]), extra, **({} if entries is None else {"baseline": entries}))
    return f"Before {what}, {why}." if why else None


def uncommitted(cfg: dict, st: dict, sha: str) -> str | None:
    """None, or why: the review reads the work folder, so it must hold only the
    pushed tree. Files that git ignores do not count: no commit holds them, and
    a step that runs the tests leaves them (__pycache__, .pytest_cache; the guard
    removes these before). git status runs on a temporary index in the item
    folder, from read-tree HEAD: a change behind --skip-worktree or
    --assume-unchanged in the real index shows, with its path and no content.
    The text names at most 10 paths, sorted; uncommitted.txt in the item folder
    holds all of them, and a check with no path removes it. A path with a
    character below U+0020, U+007F, " or \\ is quoted, as json.dumps writes it.
    commit_rework runs this check too when the rework commits nothing."""
    folder, index = st["work"]["folder"], state.item_dir(cfg, st["id"]) / "status.index"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    index.unlink(missing_ok=True)
    try:  # the real index can hide a change behind --skip-worktree or --assume-unchanged
        for args in (("read-tree", "HEAD"), ("status", "--porcelain", "-z", "--untracked-files=all", "--no-renames")):
            r = _git(folder, *args, env=env)
            if r.returncode != 0:
                return f"Before the push, git {args[0]} failed: {' '.join(r.stderr.split())}"
    finally:
        index.unlink(missing_ok=True)
    paths = sorted({e[3:] for e in r.stdout.split("\0") if e})
    file = state.item_dir(cfg, st["id"]) / "uncommitted.txt"
    if not paths:
        file.unlink(missing_ok=True)
        return None
    # 1 line for each path: a control character, a quote or a backslash gives the JSON form
    paths = [json.dumps(p, ensure_ascii=False) if re.search(r'[\x00-\x1f\x7f"\\]', p) else p for p in paths]
    file.write_text("".join(p + "\n" for p in paths), encoding="utf-8")
    more = f" and {len(paths) - 10} more" if len(paths) > 10 else ""
    # the instruction before the list: the cut at messages.max_chars shortens only the list
    return (f"Before the push, the work folder has changes that are not in {sha}. Commit them or remove them,"
            f" then answer. All {len(paths)} paths are in {file}: {', '.join(paths[:10])}{more}.")


def deliver(cfg: dict, st: dict, sha: str) -> str | None:
    """The scan, then the push of `sha` and the pull request; None, or why the item waits."""
    title, body = push.pr_text(st)
    why = guard_stop(cfg, st, "the push", [title, body])  # whatever the guard of the runner
    if why:
        return why
    why = uncommitted(cfg, st, sha)  # the scan ran check_git
    if why:
        return why
    try:
        push.publish(cfg, st, sha, title, body)
    except push.PushError as e:
        return f"The push stopped: {e}"
    st["pushed"] = sha
    return None


def push_retry(st: dict) -> str | None:
    """The sha of the READY of the last step, a build whose push failed, while it is still the head of the work
    folder; else None. A head that changed after READY runs the build again."""
    step = (st["steps"] or [None])[-1]
    if (st["stage"] != "build" or not step or step["role"] != "builder" or step.get("fallback")
            or (step["outcome"] or {}).get("verdict") != "READY"):
        return None
    sha = step["last_line"][len("BUILD: READY "):]
    return sha if sha == step["head_after"] == head(st["work"]["folder"]) and sha != st.get("pushed") else None


def commit_rework(cfg: dict, st: dict, step: dict) -> str | None:
    """The rework step does not commit: the script commits the work folder, then
    pushes. No change: no commit, and a push only of a head that is not pushed yet."""
    folder = st["work"]["folder"]
    unsafe = guard.check_git(folder)
    if unsafe:
        return f"Before the commit after the rework, {unsafe}."
    r = _git(folder, "add", "-A")
    if r.returncode == 0:
        r = _git(folder, "diff", "--cached", "--quiet")
        # a merge resolved to the tree of HEAD stages nothing, but still needs its merge commit
        merging = r.returncode == 0 and _git(folder, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0
        if r.returncode == 0 and not merging:
            # an unpushed head (a push that failed before an answer, a commit of the step) is pushed now
            # add -A skips a change behind --skip-worktree or --assume-unchanged
            return (uncommitted(cfg, st, st["pushed"]) if step["head_after"] == st.get("pushed")
                    else deliver(cfg, st, step["head_after"]))
        if r.returncode == 1 or merging:
            r = _git(folder, "commit", "-q", "--no-verify", "-m",
                     f"fix: rework round {st['rounds_used'] + 1} (item {st['id']})")
    if r.returncode != 0:
        return f"The commit after the rework failed: {' '.join((r.stderr or r.stdout).split())}"
    set_head(st, step, head(folder))
    return deliver(cfg, st, step["head_after"])


SELF_CHECK = re.compile(r"SELF-CHECK: ([0-9]{1,9}) of ([0-9]{1,9}) mutants killed, ([0-9]{1,9}) survived, by builder")
NO_MUTANTS = re.compile(r"SELF-CHECK: no mutants, by builder: \S.*")


def ready_rule(step: dict) -> str | None:
    """None, or why a READY build on a fallback runner is not READY: the reply needs a SELF-CHECK line whose
    k + s = n, each of its CODE-REVIEW lines a nested call that exited 0 (the shim's exit: an exit of 0 and a
    status of None or SUCCESS), and the head named on its last line."""
    try:
        lines = [x.strip() for x in Path(reply_path(step)).read_text(encoding="utf-8", errors="replace").splitlines()]
    except OSError:
        lines = []
    if not any(NO_MUTANTS.fullmatch(x) or ((m := SELF_CHECK.fullmatch(x)) and int(m[1]) + int(m[3]) == int(m[2]))
               for x in lines):
        return "no SELF-CHECK line with k + s = n"
    ok = set()
    try:
        for x in (Path(step["run_folder"]) / "nested.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                call = json.loads(x)
            except ValueError:
                continue
            if (isinstance(call, dict) and call.get("exit") == 0 and call.get("status") in (None, "SUCCESS")
                    and isinstance(call.get("code_review"), str)):
                ok.add(call["code_review"].strip())
    except OSError:  # no nested log: no CODE-REVIEW line is backed
        pass
    bad = next((x for x in lines if x.startswith("CODE-REVIEW:") and x not in ok), None)
    if bad:
        return f"no nested call with exit 0 gave {bad}"
    sha = (step["last_line"] or "")[len("BUILD: READY "):]
    return None if sha == step["head_after"] else f"the reply names {sha}, but the head is {step['head_after']}"


def fall_back(cfg: dict, st: dict, step: dict, options: tuple) -> bool:
    """The first build of an item, on a runner of options (fallback_runners), that ends not OK, BLOCKED or not READY
    by ready_rule: the step gets fallback, the retry stays, and the next build runs on the role map (builder_runner)
    at once. A later build on the same runner (the role map names it too) keeps the retry rule: a fallback never
    repeats."""
    if (step["role"] != "builder" or step["runner"] not in options
            or next(s for s in st["steps"] if s["role"] == "builder") is not step):
        return False
    verdict = (step["outcome"] or {}).get("verdict")
    if step["status"] != "OK":
        why = f"{step['status']}: {step['reason']}"
    elif verdict == "BLOCKED":
        why = "BLOCKED"
    elif verdict != "READY":
        why = f"not READY: the last line does not fit item {st['id']}"
    else:
        why = ready_rule(step)
        why = why and f"not READY: {why}"
    if not why:
        return False
    step["fallback"] = why
    events.append(cfg, "builder_fallback", st["id"], step=step["n"], runner=step["runner"], reason=why)
    return True


def _finish_review(cfg: dict, tr, st: dict, folder: str | None) -> None:
    blocking = sum(v for v in st["review_pass"].values() if v)
    st["review_pass"] = {}
    st["retried"] = False
    if blocking == 0:
        st["records"]["repeats"] = []
        st.update(stage="delivery", status="ready")  # run_next publishes it after the save
        record_diff(st)
        return
    st["records"]["repeats"] = rework_repeat.find_repeats(cfg, st)
    st["stage"] = "rework"
    if st["rounds_used"] >= st["limits"]["rounds"]:
        wait(cfg, tr, st, 4, f"The review has {blocking} blocking findings after {st['rounds_used']}"
                             " rework rounds.", folder)
    else:
        events.append(cfg, "rework", st["id"], by="auto", round=st["rounds_used"] + 1, cause="reviewer")


def _reply_lines(step: dict) -> list[str] | None:
    """The stripped lines of the reply of step, or None when it cannot be read. With no reply.txt, the text is
    the final text that the adapter of the step (its counters.json) parses from stdout.txt, for example the last
    message of a codex event stream; else stdout.txt as it is."""
    path = Path(reply_path(step))
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if path.name == "stdout.txt":
        text = _final_text(path.parent, text)
    return [x.strip() for x in text.splitlines()]


def _final_text(run: Path, stdout: str) -> str:
    """The final text that the adapter named in the counters.json of run parses from stdout, else stdout."""
    from runner import adapters
    try:
        counters = json.loads((run / "counters.json").read_text(encoding="utf-8"))
        final = adapters.get(counters["adapter"]).parse(stdout, {"model": str(counters.get("model", ""))}).final_text
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ImportError, RecursionError):
        return stdout
    return final if isinstance(final, str) else stdout


def second_counts(lines: list[str]) -> list[int] | None:
    """The 6 counts of the last SECOND-REVIEW line of lines, or None."""
    found = [m for x in lines if (m := SECOND_LINE.fullmatch(x))]
    return [int(v) for v in found[-1].groups()] if found else None


def head_lines(lines: list[str]) -> list[tuple]:
    """(severity, grade or None, blocking) of each finding head line: `[<Severity>] <Grade> ...`, where
    `Not verified` or another word is no grade, and a line that ends with ` (blocking)` is blocking."""
    from wb import gate  # here: it imports this module
    out = []
    for x in lines:
        m = gate.FINDING.match(x)
        if m:
            word = (x[m.end():].split() or [None])[0]
            out.append((m.group(1), word if word in GRADES else None, x.endswith(" (blocking)")))
    return out


def grade_check(cfg: dict, st: dict, step: dict) -> str | None:
    """None, or the text of the wait (case 2) for the reviewer reply of step: the first fault in the order
    no_second_line, count_off, ungraded, bad_grade, count_mismatch. An unreadable reply has no line."""
    texts, second = grade_texts(cfg), second_review(st)
    total = int(second["last_line"].split()[1]) if second else 0  # the CODE-REVIEW total of the second review
    lines = _reply_lines(step)
    if total:
        counts = second_counts(lines or [])
        if counts is None:
            return texts["no_second_line"].format(total=total, step=second["n"])
        verify = sum(1 for x in lines if VERIFY_LINE.fullmatch(x))
        if counts[0] != total or sum(counts[1:]) != total or verify != total:
            return texts["count_off"].format(total=total, sum=sum(counts[1:]), lines=verify)
    serious = [(sev, grade, blocking) for sev, grade, blocking in head_lines(lines or [])
               if sev in ("Critical", "High") or blocking]
    ungraded = sum(1 for _, grade, _ in serious if grade is None)
    if ungraded:
        return texts["ungraded"].format(count=ungraded)
    bad = sum(1 for _, grade, _ in serious if grade in ("Unlikely", "Contrived"))
    if bad:
        return texts["bad_grade"].format(count=bad)
    count = sum(1 for sev, _, blocking in serious if blocking and sev in ("Critical", "High"))
    said = step["outcome"]["blocking"]  # REWORK - n needs n = count, CLOSE needs 0
    return texts["count_mismatch"].format(said=said, count=count) if said != count else None


def advance(cfg: dict, tr, st: dict, role: str, step: dict) -> None:
    """The transition after 1 step."""
    stage, line, folder = st["stage"], step["last_line"], step["run_folder"]
    if not step["outcome"]:
        events.append(cfg, "step_failed", st["id"], role=role, status=step["status"], reason=step["reason"])
        if role == "second-reviewer" and step["status"] == "UNAVAILABLE":
            # not verified, never a pass, and no stop
            st["not_verified"].append(f"step {step['n']}: the second review did not run: {step['reason']}")
            st["review_pass"][role] = None
        elif not st["retried"]:
            st["retried"] = True  # a step that is not OK runs once more
            return
        else:
            why = step["reason"] if step["status"] != "OK" else f"the last line does not fit item {st['id']}: {line}"
            return wait(cfg, tr, st, 2, f"The {role} step ended {step['status']} twice: {why}", folder)
    st["retried"] = False
    verdict = (step["outcome"] or {}).get("verdict")
    if stage == "spec-check":
        st["records"].pop("spec_delta", None)  # a delta check with a verdict is done
        if verdict == "GO":
            st["stage"] = "build"
        else:
            wait(cfg, tr, st, 2, spec_answer.texts(cfg)["wait_text"].format(line=line), folder,
                 spec_questions=True)
    elif stage == "build":
        if verdict == "READY":
            sha = line[len("BUILD: READY "):]
            why = (f"The build reply names {sha}, but the head of the work folder is {step['head_after']}."
                   if sha != step["head_after"] else deliver(cfg, st, sha))
            if why:
                return wait(cfg, tr, st, 2, why, folder)
            st["stage"] = "review"
        else:
            wait(cfg, tr, st, 2, f"The build stopped: {line}", folder)
    elif stage == "review":
        if step["outcome"] and role == "reviewer":
            why = grade_check(cfg, st, step)
            if why:  # a person reads the reply: no retry
                return wait(cfg, tr, st, 2, why, folder)
        if step["outcome"]:  # only the reviewer's checked count blocks: it verified the second review
            st["review_pass"][role] = step["outcome"]["blocking"] if role == "reviewer" else 0
        if any(r not in st["review_pass"] for r in roles_of(st, cfg)):
            return
        _finish_review(cfg, tr, st, folder)
    elif stage == "rework":
        if verdict == "DONE":
            why = commit_rework(cfg, st, step)
            if why:
                return wait(cfg, tr, st, 2, why, folder)
            if st["records"].pop("free_round", False):
                st["records"].pop("gate_last", None)  # a free round once for each gate conflict
            else:
                st["rounds_used"] += 1
            st["stage"] = "review"
        else:
            wait(cfg, tr, st, 2, rework_repeat.blocked_text(cfg, st, line), folder)


def approved(st: dict, kind: str) -> bool:
    return any(a["kind"] == kind and not a.get("void") for a in st["approvals"])


def high_approved(st: dict) -> bool:
    """The build gate of a High item: a valid high approval of the spec counts only when the first
    spec_bytes bytes of the stored spec text have its spec_sha256, in the repository of the item.
    An old head-bound high approval (no spec_sha256) keeps the rule of approved()."""
    try:
        data = Path(st["spec"]["path"]).read_bytes()
    except (OSError, TypeError):  # TypeError: a path of None
        data = None
    if data is not None and hashlib.sha256(data).hexdigest() != st["spec"]["sha256"]:
        data = None  # the file is not the spec text that intake stored
    for a in st["approvals"]:
        if a["kind"] != "high" or a.get("void"):
            continue
        if "spec_sha256" not in a:
            return True
        if (data is not None and "url" in a and a["url"] == st["work"]["url"]
                and hashlib.sha256(data[:a["spec_bytes"]]).hexdigest() == a["spec_sha256"]):
            return True
    return False


def keep_approvals(st: dict, data: bytes, same_repo: bool, now: str) -> None:
    """The prefix rule for a new spec text: a high approval stays (kept) when the first spec_bytes bytes of data
    have its spec_sha256 in the same repository; each other approval is void."""
    for a in st["approvals"]:
        prefix = data[:a.get("spec_bytes")]  # a shorter spec fails the hash; no spec_sha256 never matches
        if (a["kind"] == "high" and not a.get("void") and same_repo
                and hashlib.sha256(prefix).hexdigest() == a.get("spec_sha256")):
            a.setdefault("kept", []).append(now)  # the new spec only appends to the approved text
        else:
            a.setdefault("void", now)


def refusal(st: dict) -> str | None:
    """Why wb answer refuses an answer to the item, or None."""
    q = st["question"] or {}
    if st["status"] != "waiting":
        return f"item {st['id']} does not wait for the owner (status {st['status']})"
    if q.get("spec_questions"):
        return "the spec check asked questions: amend the spec, then run wb intake again"
    if q.get("budget"):  # an answer cannot raise a limit: only the owner's spec sets them
        return "the budget is spent: raise the limits in the spec, then run wb intake again"
    if q.get("case") == 3:
        return f"case 3 waits for wb approve {st['id']} high"
    return None


def front_end_refusal(st: dict) -> str | None:
    """Why a front end may not clear the wait of the item, or None: each case but 2 waits for the host terminal."""
    q = st.get("question") if isinstance(st.get("question"), dict) else {}
    case = q.get("case")
    if not isinstance(case, int) or isinstance(case, bool):  # a list or dict is unhashable; 2.0 is not case 2
        case = "unknown"
    if st["status"] != "waiting" or case == 2:
        return None
    name = f" ({OWNER_WAITS[case]})" if case in OWNER_WAITS else ""
    return f"case {case}{name} waits for the owner at the host terminal"


def _wait_minutes(q: dict) -> int | None:
    since = q.get("since")
    if not isinstance(since, str):
        return None
    try:
        start = dt.datetime.fromisoformat(since)
    except ValueError:
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=dt.timezone.utc)
    return max(0, int((utc_now() - start).total_seconds() // 60))


def answer_event(cfg: dict, item_id: str, q: dict, by: str) -> None:
    """Append 1 `answer` event and 1 `wait_end` event for the ended wait `q`."""
    events.append(cfg, "answer", item_id, by=by, case=q.get("case"),
                  key=events.key(q.get("case"), q.get("text")), minutes=_wait_minutes(q))
    wait_end(cfg, item_id, q, "answer")


def wait_end(cfg: dict, item_id: str, q: dict, how: str) -> None:
    """Append 1 `wait_end` event for the ended wait `q`; how: answer, approve or close."""
    events.append(cfg, "wait_end", item_id, key=events.key(q.get("case"), q.get("text")), minutes=_wait_minutes(q),
                  how=how)


def answer(cfg: dict, item_id: str, file: str, by: str = "owner", front_end: bool = False) -> str | None:
    """Store the owner's answer for the next step and set the item running.
    Returns None, or the reason of a refusal. It holds answer.flock from the load to the save.
    front_end: refuse each wait that is not case 2, which the owner clears at the host terminal.
    A spec_questions wait takes the route of wb/spec_answer.py."""
    spec_answer.texts(cfg)  # a bad config value: a usage error before any write
    if not state.exists(cfg, item_id):
        state.load(cfg, item_id)  # the usage error of a missing state, with no lock
    with state.answer_lock(cfg, item_id):
        st = state.load(cfg, item_id)
        if st["status"] == "waiting" and (st["question"] or {}).get("spec_questions"):
            return spec_answer.answer(cfg, st, file, by)
        why = refusal(st) or (front_end_refusal(st) if front_end else None)
        if why:
            return why
        try:
            data = Path(file).read_bytes()
        except OSError as e:
            raise UsageError(f"cannot read the answer {file}: {e}") from e
        store(cfg, st, data, by)
    return None


def store(cfg: dict, st: dict, data: bytes, by: str = "owner") -> None:
    """Add data to the answers of the item and set it running."""
    item_id = st["id"]
    ended = st["question"] if st["status"] == "waiting" and isinstance(st.get("question"), dict) else None
    dest = state.item_dir(cfg, item_id) / "answers" / f"{len(st['answers']) + 1:03d}.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    st["answers"].append(str(dest))
    st["records"].setdefault("answers", []).append(
        {"file": dest.name, "case": (st["question"] or {}).get("case"), "time": _utc(), "by": by})
    st.update(status="running", question=None)
    state.save(cfg, st)
    if ended is not None:
        answer_event(cfg, item_id, ended, by)


def last_head(st: dict) -> str | None:
    return next((s["head_after"] for s in reversed(st["steps"]) if s["head_after"]), None)


def tier_refusal(st: dict, new_tier: str, head_sha: str | None) -> str | None:
    """The reason that the tier of st cannot become new_tier, or None."""
    if head_sha is not None:
        return "a tier raise binds to no head: no --head"
    if st["records"].get("merge"):
        return f"item {st['id']} is merged: the tier cannot change"
    if st["tier"] not in TIERS:
        raise UsageError(f"item {st['id']} has an unknown tier {st['tier']!r}")
    if TIERS.index(new_tier) <= TIERS.index(st["tier"]):
        return f"the tier is already {st['tier']}: wb never lowers a tier; a lower tier is a new intake"
    return None


def forget_delivery(cfg: dict, item_id: str) -> None:
    """Remove the <name>.done markers of deliver/<head>/ (all heads) of the item, so that the next wb deliver runs
    each delivery call again (a gate passed at the old tier is not reused); the output files stay."""
    try:
        for marker in (state.item_dir(cfg, item_id) / "deliver").glob("*/*.done"):
            marker.unlink(missing_ok=True)
    except OSError as e:
        raise UsageError(f"cannot remove the delivery markers of item {item_id}: {e}") from e


def approve(cfg: dict, item_id: str, kind: str, head_sha: str | None, stdin, out,
            warn: list | None = None) -> tuple[str | None, str | None]:
    """The only way an approval enters the state: the owner types the item id
    at a terminal. A merge or live approval binds to the last head of the item, which a
    given head_sha must equal; a high approval binds to the spec that intake checked.
    A tier kind raises the tier of an item that is not merged, binds to nothing and returns (None, "from <old>");
    when its event is not written it adds the reason to warn (or prints it to stderr when warn is None).
    Returns (None, the head or the spec sha256), or (the reason of a refusal, None). It does not merge."""
    if not stdin.isatty():
        return "wb approve needs a terminal: the owner types it", None
    st = state.load(cfg, item_id)
    if kind not in APPROVALS:
        raise UsageError(f"unknown approval {kind!r} (known: {', '.join(APPROVALS)})")
    from wb import run  # here: wb.run imports this module
    if kind.startswith("tier-"):
        new_tier = kind[len("tier-"):].capitalize()
        why = tier_refusal(st, new_tier, head_sha)
        if why:
            return why, None
        old_tier = st["tier"]
        url, spec_sha = st["work"].get("url"), st["spec"]["sha256"]  # the item at the prompt: checked again
        prompt = f"Raise the tier of item {item_id} from {old_tier} to {new_tier}. Type the item id: "
    elif kind == "high":
        if head_sha is not None:
            return "a high approval binds to the spec: no --head", None
        if run.holder(run.lock_path(cfg, item_id)) is not None:
            return "a run is active: approve when it stops", None
        sha = st["spec"]["sha256"]
        try:
            data = Path(st["spec"]["path"]).read_bytes()
        except (OSError, TypeError):  # TypeError: a path of None
            data = None
        if data is None or hashlib.sha256(data).hexdigest() != sha:
            return "the spec changed since intake: run wb intake again", None
        prompt = f"Approve high of item {item_id} at spec {st['spec']['path']} sha256 {sha}. Type the item id: "
        url = st["work"]["url"]  # the repository of the item: the build gate checks it again
        record = {"kind": kind, "spec_sha256": sha, "spec_bytes": len(data), "url": url}
    else:
        if head_sha is not None and not SHA40.fullmatch(head_sha):
            return "the head must be a full SHA: 40 hex characters", None
        sha = last_head(st)
        if sha is None:
            return "the item has no head yet: wb run-next makes it", None
        if head_sha not in (None, sha):
            return f"the head is not the last head of the item ({sha})", None
        prompt = f"Approve {kind} of item {item_id} at {sha} (the last head of the item). Type the item id: "
        record = {"kind": kind, "head": sha}
        url, spec_sha = st["work"].get("url"), st["spec"]["sha256"]  # the item at the prompt: checked again
    out.write(prompt)
    out.flush()
    if stdin.readline().strip() != item_id:
        return "the typed id is not the item id", None
    path = run.lock_path(cfg, item_id)
    with state.answer_lock(cfg, item_id):
        # the OS lock of run.take on run.flock, held to the save: a wb deliver or wb gate, which takes no
        # answer.flock, is Busy until the save; no run.lock, so no page shows a run
        try:
            fd = os.open(path.with_name("run.flock"), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as e:
            raise UsageError(f"cannot lock the run of item {item_id}: {e}") from e
        try:
            try:
                state.lock_fd(fd, wait=False)
            except OSError as e:
                if run.lock_held(e):  # held: by a run, a wb deliver or a wb gate
                    return "a run is active: approve when it stops", None
                raise UsageError(f"cannot lock the run of item {item_id}: {e}") from e
            try:
                try:  # before the load: nothing is read during a deploy
                    run.check_deploy()
                except run.Deploying as e:
                    return str(e), None
                # after both locks: a run, an answer or an intake may have saved while the owner typed, and a run
                # that held run.flock may have saved just before it let go
                st = state.load(cfg, item_id)
                if run.holder(path) is not None:
                    return "a run is active: approve when it stops", None
                if kind.startswith("tier-"):
                    if (st["work"].get("url"), st["spec"]["sha256"]) != (url, spec_sha):  # a new intake: first
                        return "the item changed while you typed: run the command again", None
                    if (st["tier"], st["records"].get("merge")) != (old_tier, None):  # a merge or another raise
                        return "the item changed since the prompt: run wb approve again", None
                    forget_delivery(cfg, item_id)  # before the save: a failed save leaves only a call run again
                    st["tier"] = new_tier
                    st["records"].setdefault("tier_raises", []).append(
                        {"from": old_tier, "to": new_tier, "by": "owner", "time": _utc()})
                    state.save(cfg, st)
                    try:  # the state record is the source of truth: a lost event is a warning, not a failure
                        written = events.append(cfg, "tier_raise", item_id,
                                                **{"from": old_tier, "to": new_tier, "by": "owner"})
                        error = None if written else "the events file cannot be written"
                    except OSError as e:
                        error = str(e)
                    if error is not None and warn is not None:
                        warn.append(f"the tier_raise event is not written: {error}")
                    elif error is not None:
                        print(f"wb: the tier_raise event is not written: {error}", file=sys.stderr)
                    return None, f"from {old_tier}"
                if kind == "high":
                    try:  # the file too: an edit or a delete while the owner typed
                        data = Path(st["spec"]["path"]).read_bytes()
                    except (OSError, TypeError):  # TypeError: a path of None
                        data = None
                    if data is None or hashlib.sha256(data).hexdigest() != st["spec"]["sha256"]:
                        return "the spec changed since intake: run wb intake again", None
                    if (st["work"]["url"], st["spec"]["sha256"]) != (url, sha):  # an intake of another repository or spec
                        return "the item changed since the prompt: run wb approve again", None
                elif (last_head(st), st["work"].get("url"), st["spec"]["sha256"]) != (sha, url, spec_sha):  # a step
                    return "the item changed since the prompt: run wb approve again", None  # or an intake
                st["approvals"].append({**record, "by": "owner", "time": _utc()})
                ended = None
                if kind == "high" and st["status"] == "waiting" and (st["question"] or {}).get("case") == 3:
                    ended = st["question"]
                    st.update(status="running", question=None)
                state.save(cfg, st)
                if ended is not None:  # with run.flock held: a deploy cannot start until the event is appended
                    wait_end(cfg, item_id, ended, "approve")
            finally:
                state.unlock_fd(fd)
        finally:
            os.close(fd)  # every case: on POSIX the close ends the flock
    return None, sha


def run_next(cfg: dict, personas: dict, item_id: str, clock=time.monotonic) -> dict:
    """Run steps until the item waits or is ready; return the state."""
    spec_answer.texts(cfg)  # a bad config value: a usage error before any write
    grade_texts(cfg)
    rework_repeat.settings(cfg)
    st = state.load(cfg, item_id)
    tr = tracker.make(cfg)
    was = st["status"]
    # wait saves, then publishes, and the caller saves again: answer.flock from the wait to that later save, so an
    # answer that the wait wakes waits for it and is never overwritten; never held while a step runs
    held = lambda: state.answer_lock(cfg, item_id)  # noqa: E731
    if st["status"] == "running":
        check_work_tree(st["work"]["folder"])
        why = remember_remote(cfg, st)
        if why:
            with held():
                wait(cfg, tr, st, 2, why)
                state.save(cfg, st)
        with held():
            recover(cfg, tr, st, fallback_runners(personas))
    mark = clock()
    while st["status"] == "running":
        if st["stage"] == "delivery":  # an answer after an unpriced last step
            st["status"] = "ready"
            record_diff(st)
            state.save(cfg, st)
            break
        sha = push_retry(st)
        if sha:  # only the push runs again: no paid step, and before the budget stop
            why = deliver(cfg, st, sha)
            with held():
                if why:
                    wait(cfg, tr, st, 2, why, st["steps"][-1]["run_folder"])
                else:
                    st["stage"] = "review"
                state.save(cfg, st)
            continue
        why = budget_stop(cfg, st)
        if why:
            with held():
                wait(cfg, tr, st, 1, why, budget=True)
                state.save(cfg, st)
            break
        if st["stage"] == "build" and st["tier"] == "High" and not high_approved(st):
            with held():
                wait(cfg, tr, st, 3, f"Item {st['id']} is High tier: the build waits for"
                                     f" python -m wb approve {st['id']} high in the runner clone.")
                state.save(cfg, st)
            break
        role = next_role(st, cfg)
        if role is None:  # Low-tier spec stopped asking or vanished after reviewer already finished
            with held():
                _finish_review(cfg, tr, st, st["steps"][-1]["run_folder"] if st["steps"] else None)
                state.save(cfg, st)
            continue
        def charge(step):
            nonlocal mark
            now = clock()
            st["seconds"] += now - mark  # the item time: the wall clock of run-next, without owner waits
            mark = now
            if isinstance(step["usd"], (int, float)):  # None: the runner gave no usage, as when it did not start
                st["usd"] += step["usd"]
        with ExitStack() as admission:
            # a first build may join a trial or take a place of option_runner
            if role == "builder" and (small_runner(personas)[1] is not None or any(fallback_runners(personas))):
                admission.enter_context(trial_lock(cfg))  # to the save of the open step
            runner = builder_runner(cfg, personas, st, role)  # 1 choice for the guard check and the step
            if config.guard(config.runner_config(cfg, runner)):
                why = guard_stop(cfg, st, f"the {role} step")
                if why:
                    with held():
                        wait(cfg, tr, st, 2, why)
                        state.save(cfg, st)
                    break
            step = run_one(cfg, tr, st, role, runner, opened=admission.close,
                           notes=role == "builder" and runner in fallback_runners(personas),
                           options=fallback_runners(personas), charge=charge)
        with held():
            if not step.get("fallback"):  # run_one set it with the save of the step
                advance(cfg, tr, st, role, step)
            budget_alerts(cfg, tr, st)
            tr.set_field(st["id"], cfg["tracker"]["subagent_cost_field"],
                         round(sum(s["usd"] for s in st["steps"] if isinstance(s["usd"], (int, float))), 6))
            if step["usd"] == "unpriced" and st["status"] != "waiting":
                wait(cfg, tr, st, 1, f"Step {step['n']} ({role}) is unpriced: cost/prices.json has no price for"
                                     " its model, so the dollars of the item are not known.", step["run_folder"])
            state.save(cfg, st)
    if was == "running" and st["status"] == "ready":  # each way to ready saved it: publish only now
        events.append(cfg, "ready", st["id"], tier=st["tier"])
        ado.sync(cfg, st["id"], "ready")
        third.start(cfg, st)  # after the save of ready: the child never holds it up
    return st
