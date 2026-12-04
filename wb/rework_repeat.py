"""Repeated-finding detection, earlier-round inputs, and stop texts for the rework step."""

from __future__ import annotations

import re
import string
import subprocess

from runner import UsageError
from wb import guard

DEFAULTS = {
    "margin": 3,
    "stopped_text": "The rework stopped: {line}",
    "repeat_text": "Rework round {round} stops at a repeated finding. Design question: {question}",
}
FIELDS = {"stopped_text": {"line"}, "repeat_text": {"round", "question"}}
SAMPLES = {"line": "x", "round": 1, "question": "x"}  # runtime types of the placeholders


def _fields(value: str) -> set | None:
    """The placeholder names of value, or None when it does not format with SAMPLES."""
    try:
        names = {name for _, name, _, _ in string.Formatter().parse(value) if name is not None}
        value.format(**{name: SAMPLES.get(name, "1") for name in names})
    except (ValueError, KeyError, IndexError, AttributeError, TypeError):
        return None
    return names


def settings(cfg: dict) -> dict:
    """The [rework_repeat] config values with code defaults; a bad value is a usage error."""
    conf = cfg.get("rework_repeat", {})
    if not isinstance(conf, dict):  # a table of another type: each key is bad, margin first
        conf = dict.fromkeys(DEFAULTS)
    margin = conf.get("margin", DEFAULTS["margin"])
    if isinstance(margin, bool) or not isinstance(margin, int) or not 0 <= margin <= 20:
        raise UsageError("the config key rework_repeat.margin must be a whole number from 0 to 20:"
                         " see config/workbench.example.toml")
    out: dict = {"margin": margin}
    for key in ("stopped_text", "repeat_text"):
        value = conf.get(key, DEFAULTS[key])
        if not (isinstance(value, str) and value.strip() and "\n" not in value and "\r" not in value
                and _fields(value) == FIELDS[key]):
            raise UsageError(f"the config key rework_repeat.{key} must be 1 line of text:"
                             " see config/workbench.example.toml")
        out[key] = value
    return out


def done_reworks(st: dict) -> list[dict]:
    """Rework steps that ended DONE, in step order."""
    return [s for s in st["steps"] if s["stage"] == "rework" and (s.get("outcome") or {}).get("verdict") == "DONE"]


def earlier_rounds(st: dict, since: int) -> tuple[list[tuple[int, dict]], list[tuple[int, str, str]]]:
    """(earlier reviews as (k, step), earlier DONE reworks as (r, head_before, head_after)).
    Empty when there is no earlier DONE rework round."""
    done = done_reworks(st)
    if not done:
        return [], []
    done_ns = [s["n"] for s in done]
    reviews = [
        (1 + sum(1 for rn in done_ns if rn < s["n"]), s)
        for s in st["steps"]
        if s["stage"] == "review" and s["role"] in ("reviewer", "second-reviewer")
        and s.get("outcome") and s["n"] < since
    ]
    reworks = [
        (r, s["head_before"], s["head_after"])
        for r, s in enumerate(done, 1)
        if s.get("head_before") and s.get("head_after")
    ]
    return reviews, reworks


BLAME_LINE = re.compile(r"^([0-9a-f]{40,64}) [0-9]+ ([0-9]+)(?: [0-9]+)?$")
LINE_NUM = re.compile(r"[1-9][0-9]{0,8}")


def _parse_cite(line: str, finding_re, grades: tuple[str, ...]) -> tuple[str, int] | None:
    """(path, line) of a `[Critical|High] <Certain|Likely> <path>:<line> - ...` head line, else None."""
    m = finding_re.match(line)
    if not m or m.group(1) not in ("Critical", "High"):
        return None
    rest = line[m.end():]
    if not rest.startswith(" "):
        return None
    parts = rest[1:].split(" ", 1)
    if len(parts) != 2 or parts[0] not in ("Certain", "Likely") or parts[0] not in grades:
        return None
    cite, sep, _ = parts[1].partition(" - ")
    if not sep:
        return None
    path, colon, lineno = cite.rpartition(":")
    if not colon or not path or not LINE_NUM.fullmatch(lineno):
        return None
    return path, int(lineno)


def _blame_hit(folder: str, path: str, line: int, margin: int, commits: dict[str, int]) -> str | None:
    """Flag line if git blame within margin lines of line hits an earlier rework commit, else None."""
    a, b = max(1, line - margin), line + margin
    try:
        r = subprocess.run(
            [*guard.GIT, "blame", "--porcelain", "-L", f"{a},{b}", "HEAD", "--", path],
            cwd=folder,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    hits = []
    for raw in r.stdout.splitlines():
        m = BLAME_LINE.match(raw)
        if m and m.group(1) in commits:
            blamed_line = int(m.group(2))
            hits.append((abs(blamed_line - line), blamed_line, commits[m.group(1)], m.group(1)[:12]))
    if not hits:
        return None
    _, blamed_line, r_num, sha12 = min(hits)
    return f"- Repeated cite: {path}:{line} - rework {r_num} changed line {blamed_line} in {sha12}"


def find_repeats(cfg: dict, st: dict) -> list[str]:
    """Flag current reviewer [Critical|High] <Certain|Likely> cites within margin lines of an earlier rework commit."""
    from wb import gate, machine  # local import: machine imports this module

    commits = {
        ha: r
        for r, s in enumerate(done_reworks(st), 1)
        if (hb := s.get("head_before")) and (ha := s.get("head_after")) and ha != hb
    }
    if not commits:
        return []
    reviewers = [s for s in machine.inputs(st, "rework") if s["role"] == "reviewer"]
    if not reviewers:
        return []
    lines = machine._reply_lines(reviewers[-1])
    if not lines:
        return []
    margin = settings(cfg)["margin"]
    folder = (st.get("work") or {}).get("folder")
    if not folder:
        return []
    flags = []
    for x in lines:
        parsed = _parse_cite(x, gate.FINDING, machine.GRADES)
        if parsed is None:
            continue
        hit = _blame_hit(folder, parsed[0], parsed[1], margin, commits)
        if hit:
            flags.append(hit)
    return flags


REPEAT_PREFIX = "REWORK: BLOCKED - repeated finding: "


def blocked_text(cfg: dict, st: dict, line: str) -> str:
    """Wait text for a REWORK: BLOCKED last line."""
    conf = settings(cfg)
    if line.startswith(REPEAT_PREFIX):
        question = line[len(REPEAT_PREFIX):].strip()
        if question:
            return conf["repeat_text"].format(round=st["rounds_used"] + 1, question=question)
    return conf["stopped_text"].format(line=line)

