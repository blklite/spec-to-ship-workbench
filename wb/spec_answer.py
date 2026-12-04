"""`wb answer` at a spec-check stop: the answers go into the spec with no new full check.

The answer file has 1 line for each of the n points of the asking step (`QUESTIONS - <n> questions`):
`<k>. wording: <text>` or `<k>. change: <AC|scope|tier|live>: <text>`, blank lines skipped. The answered spec is the
old bytes, a line feed if needed, a blank line, the heading and the file, at `<item>/specs/<sha16>.md`. All wording:
the item goes to build. A change: 1 delta check (prompts/spec-delta.md) with the asking reply, the diff and the answers.
"""

from __future__ import annotations

import difflib
import hashlib
import re
import string
from pathlib import Path

from runner import UsageError
from runner.step import _utc
from wb import events, state

DEFAULTS = {
    "wait_text": "The spec check asks questions ({line}). Answer with wb answer, or amend the spec and run"
                 " wb intake again.",
    "heading": "## Answers to the spec check (step {step})",
    "bad_file": "the answer needs 1 line for each of the {n} points: <k>. wording: <text> or"
                " <k>. change: <AC|scope|tier|live>: <text>",
    "no_count": "the last spec check did not ask these questions: run wb intake again",
    "check_failed": "the answered spec fails the intake check: {problems}",
}
FIELDS = {"wait_text": {"line"}, "heading": {"step"}, "bad_file": {"n"}, "no_count": set(),
          "check_failed": {"problems"}}
SAMPLES = {"line": "x", "step": 1, "n": 1, "problems": "x"}  # the type of each field at run time
KINDS = ("AC", "scope", "tier", "live")  # a parse contract: fixed in code, never in config
LINE = re.compile(r"([1-9][0-9]*)\. (?:wording|change: (AC|scope|tier|live)): \S.*")
COUNT_DIGITS = 9  # a longer count is no count: int() of over 4300 digits raises
SPEC_CHANGED = "the spec changed since intake: run wb intake again"


def _fields(value: str) -> set | None:
    """The names of the fields of value, or None when it does not format with them (a brace, a nested field)."""
    try:
        names = {name for _, name, _, _ in string.Formatter().parse(value) if name is not None}
        value.format(**{name: SAMPLES.get(name, "1") for name in names})
    except (ValueError, KeyError, IndexError, AttributeError, TypeError):
        return None
    return names


def texts(cfg: dict) -> dict:
    """The [spec_answer] texts, the code default for each key not set; a bad value is a usage error."""
    conf = cfg.get("spec_answer", {})
    if not isinstance(conf, dict):  # a table of another type: each key is bad
        conf = dict.fromkeys(DEFAULTS)
    out = {}
    for key, default in DEFAULTS.items():
        value = conf.get(key, default)
        if not (isinstance(value, str) and value.strip() and "\n" not in value and "\r" not in value
                and _fields(value) == FIELDS[key] and (key != "heading" or value.startswith("## "))):
            raise UsageError(f"the config key spec_answer.{key} must be 1 line of text:"
                             " see config/workbench.example.toml")
        out[key] = value
    return out


def parse(data: bytes, n: int) -> list | None:
    """The kind of each point (None for wording), or None when the file is not n good lines, k 1 to n once each."""
    try:
        lines = [x for x in data.decode("utf-8").splitlines() if x.strip()]
    except UnicodeDecodeError:
        return None
    if len(lines) != n:  # before any k: a large n builds no range
        return None
    found = {}
    for x in lines:
        m = LINE.fullmatch(x)
        if not m or len(m.group(1)) > len(str(n)) or not 1 <= int(m.group(1)) <= n or int(m.group(1)) in found:
            return None
        found[int(m.group(1))] = m.group(2)
    return [found[k] for k in range(1, n + 1)]  # n lines, each k 1 to n once: each k is there


def answer(cfg: dict, st: dict, file: str, by: str) -> str | None:
    """The answer to a spec_questions wait; the caller holds answer.flock. Every check runs before any write."""
    from wb import intake, machine  # here: wb.machine imports this module
    t = texts(cfg)
    q = st["question"]
    asking = ([s for s in st["steps"] if s["role"] == "spec-checker"] or [None])[-1]
    m = asking and re.fullmatch(rf"SPEC-CHECK {re.escape(st['id'])}: QUESTIONS - ([0-9]+) questions",
                                asking["last_line"] or "")
    if not m or asking["run_folder"] != q.get("run_folder") or len(m.group(1)) > COUNT_DIGITS or int(m.group(1)) < 1:
        return t["no_count"]
    n = int(m.group(1))
    try:
        old = Path(st["spec"]["path"]).read_bytes()
    except (OSError, TypeError):  # TypeError: a path of None
        return SPEC_CHANGED
    if hashlib.sha256(old).hexdigest() != st["spec"]["sha256"]:
        return SPEC_CHANGED
    try:
        data = Path(file).read_bytes()
    except OSError as e:
        raise UsageError(f"cannot read the answer {file}: {e}") from e
    kinds = parse(data, n)
    if kinds is None:
        return t["bad_file"].format(n=n)
    new = (old + (b"" if old.endswith(b"\n") else b"\n") + b"\n"
           + t["heading"].format(step=asking["n"]).encode("utf-8") + b"\n\n" + data)
    problems = intake.check(new, cfg["specs"]["max_kb"])[0]
    if problems:
        return t["check_failed"].format(problems="; ".join(problems))
    from_sha, to_sha = st["spec"]["sha256"], hashlib.sha256(new).hexdigest()
    changes = [k for k in KINDS if k in kinds]
    item = state.item_dir(cfg, st["id"])
    spec = item / "specs" / f"{to_sha[:16]}.md"
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_bytes(new)
    diff = item / "answers" / f"{len(st['answers']) + 1:03d}.diff"
    diff.parent.mkdir(parents=True, exist_ok=True)
    diff.write_text("".join(x if x.endswith("\n") else x + "\n\\ No newline at end of file\n"
                            for x in difflib.unified_diff(
        old.decode("utf-8").splitlines(keepends=True), new.decode("utf-8").splitlines(keepends=True),
        f"spec {from_sha[:16]}", f"spec {to_sha[:16]}")), encoding="utf-8")
    st["spec"] = {"path": str(spec), "sha256": to_sha}
    machine.keep_approvals(st, new, True, _utc())
    if changes:  # the stage stays spec-check: 1 delta check runs
        st["records"]["spec_delta"] = {"step": asking["n"], "diff": str(diff), "from_sha256": from_sha,
                                       "to_sha256": to_sha}
    else:
        st["records"].pop("spec_delta", None)
        st["stage"] = "build"
    machine.store(cfg, st, data, by)
    events.append(cfg, "spec_answer", st["id"], by=by, points=n, changes=changes,
                  route="delta" if changes else "build", from_sha256=from_sha, to_sha256=to_sha)
    return None
