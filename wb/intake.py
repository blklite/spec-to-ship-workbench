"""`wb intake <spec> --id <id>`: check a spec against docs/specs.md, then create
the tracker item and the item state at stage 2 (the spec check).

A spec that is too large, lacks a header line or a section, has a bad tier or
size, an AC with no *Proof:*, or an open-question mark is refused, with 1 line
for each problem.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from contextlib import nullcontext
from pathlib import Path

from runner import UsageError, config
from runner.adapters import SAFE_VALUE
from runner.step import _utc
from wb import ado, doctor, machine, push, run, state, tracker

HEADER = ("**Status:**", "**Work item:**", "**Tier:**", "**Size:**", "**Tests that the item can retire:**")
SECTIONS = ("## Story", "## Rulings", "## Acceptance criteria", "## Non-goals", "## Checks", "## Delivery")
TIER = re.compile(r"\*\*Tier:\*\* (Low|Medium|High)\b")
SIZE = re.compile(r"\*\*Size:\*\* (Small|Medium), \$([0-9]+(?:\.[0-9]+)?), ([0-9]+(?:\.[0-9]+)?) hours?,"
                  r" ([0-9]+) rework rounds?\b")
VALUE_CATEGORIES = ("time", "money", "risk", "family", "platform")
VALUE = re.compile(r"\*\*Value:\*\* (10|[1-9]) (" + "|".join(VALUE_CATEGORIES) + r") - (.+)")
OPEN_HEADING = re.compile(r"^#{1,6}[ \t]+Open questions[ \t#]*$", re.I)
OPEN_WORD = re.compile(r"\b(TBD|TODO)\b")
FENCE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
FENCE_CLOSE = re.compile(r"`{3,}|~{3,}")
INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1")
# A repository name goes on a command line: no leading "-".
REPO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
RULING_CHECK_TIMEOUT = 60
NO_RULING_CHECK_NOTE = "NOTE: no ruling check is configured"


def without_code(text: str) -> list[str]:
    """The lines of the text with fenced blocks and inline code blanked; the line numbers stay."""
    lines, fence = [], None
    for line in text.split("\n"):
        m = FENCE.match(line)
        if fence is None and m:
            fence, line = m.group(1), ""
        elif fence is not None:
            # Only a run of the opening character, at least as long, with nothing after it closes.
            c = FENCE_CLOSE.fullmatch(line.strip())
            if c and c.group(0)[0] == fence[0] and len(c.group(0)) >= len(fence):
                fence = None
            line = ""
        lines.append(INLINE_CODE.sub(lambda c: " " * len(c.group(0)), line))
    return lines


def live_steps(text: str) -> bool | None:
    """None with no `**Live steps:**` line outside code; else True when 1 such line is not `none`."""
    found = [x.split("**Live steps:**", 1)[1].strip().lower() for x in without_code(text) if "**Live steps:**" in x]
    return any(x != "none" for x in found) if found else None


def _section(lines: list[str], heading: str) -> list[str]:
    start = next(i for i, x in enumerate(lines) if x.rstrip() == heading)
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return lines[start + 1:end]


def check(data: bytes, max_kb) -> tuple[list[str], dict]:
    """(the problems, the fields that a good spec gives)."""
    problems, fields = [], {}
    if len(data) > max_kb * 1024:
        problems.append(f"the spec is {len(data) / 1024:.1f} KB, above the limit of {max_kb} KB")
    try:
        text = data.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError:
        return problems + ["the spec is not UTF-8 text"], fields
    lines = without_code(text)
    first = next((i for i, x in enumerate(lines) if x.startswith("## ")), len(lines))
    head = lines[:first]
    title = next((x[2:].strip() for x in head if x.startswith("# ")), None)
    if not title:
        problems.append("a header line is missing: # <Title>")
    for name in HEADER:
        if not any(name in x for x in head):
            problems.append(f"a header line is missing: {name}")
    for name in SECTIONS:
        if not any(x.rstrip() == name or x.startswith(name + " ") for x in lines):
            problems.append(f"a section is missing: {name}")
    header = "\n".join(head)
    tier, size = TIER.search(header), SIZE.search(header)
    if "**Tier:**" in header and not tier:
        problems.append("a bad tier: the Tier line must start with Low, Medium or High")
    if "**Size:**" in header and not size:
        problems.append("a bad size: the Size line must be <Small | Medium>, $<dollars>, <hours> hours,"
                        " <rounds> rework rounds")
    raw_lines = text.split("\n")
    value_idx = [i for i, x in enumerate(lines) if x.startswith("**Value:**")]
    value = None
    if not value_idx:
        problems.append("a header line is missing: **Value:**")
    else:
        m = VALUE.fullmatch(raw_lines[value_idx[-1]])
        reason = m.group(3).strip()[:200] if m else ""
        if m and reason:
            value = {"points": int(m.group(1)), "category": m.group(2), "reason": reason}
        else:
            problems.append("a bad value: the Value line must be **Value:** <1-10>"
                            " <time | money | risk | family | platform> - <reason>")
    if "## Acceptance criteria" in [x.rstrip() for x in lines]:
        acs = re.split(r"\n(?=[0-9]+\. )", "\n" + "\n".join(_section(lines, "## Acceptance criteria")))
        acs = [a for a in acs if re.match(r"[0-9]+\. ", a)]
        if not acs:
            problems.append("the section Acceptance criteria has no numbered AC")
        for ac in acs:
            if "*Proof:*" not in ac:
                problems.append(f"AC {ac.split('.', 1)[0]} has no *Proof:*")
    for n, line in enumerate(lines, 1):
        if OPEN_HEADING.match(line):
            problems.append(f"line {n}: an open-question mark: an Open questions heading")
        for word in OPEN_WORD.findall(line):
            problems.append(f"line {n}: an open-question mark: {word}")
    if tier and size:
        fields = {"title": title, "tier": tier.group(1), "size": size.group(1),
                  "limits": {"usd": float(size.group(2)), "hours": float(size.group(3)),
                             "rounds": int(size.group(4))}}
        if value is not None:
            fields["value"] = value
    return problems, fields


def work_home(cfg: dict) -> Path:
    try:
        return state.under_root(cfg["work"]["home"])
    except (KeyError, TypeError):
        raise UsageError("the config has no work.home") from None


def repos(cfg: dict) -> dict:
    """The table [repos] (name: GitHub clone URL), checked; empty when the config has none."""
    table = cfg.get("repos", {})
    if not isinstance(table, dict):
        raise UsageError("the config key repos must be a table: [repos]")
    for name, url in table.items():
        if not REPO_NAME.fullmatch(name):
            raise UsageError(f"the config key repos.{name}: a bad name: use letters, digits, - and _ only")
        if not isinstance(url, str) or not push.ORIGIN.fullmatch(url):
            raise UsageError(f"the config key repos.{name}: {url!r} is not a GitHub clone URL")
    return table


def ruling_check(cfg: dict) -> list[str]:
    """The command list intake.ruling_check, checked; empty when unset."""
    table = cfg.get("intake", {})
    if not isinstance(table, dict):
        raise UsageError("the config key intake must be a table: [intake]")
    cmd = table.get("ruling_check", [])
    if not isinstance(cmd, list) or not all(isinstance(a, str) and a for a in cmd):
        raise UsageError("the config key intake.ruling_check must be a list of non-empty strings")
    return list(cmd)


def _run_ruling_check(cmd: list[str], spec_path: Path) -> list[str]:
    """Run the ruling check with spec_path appended; fail closed on any non-zero exit, error or timeout."""
    try:
        r = subprocess.run([*cmd, str(spec_path)], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=RULING_CHECK_TIMEOUT)
    except subprocess.TimeoutExpired:
        return [f"ruling check timed out after {RULING_CHECK_TIMEOUT} s"]
    except OSError as e:
        return [f"ruling check failed to start: {e}"]
    if r.returncode == 0:
        return []
    lines = [line.rstrip() for line in (r.stdout.splitlines() + r.stderr.splitlines()) if line.strip()]
    if r.returncode == 1:
        return lines or ["ruling check exited 1"]
    return [f"ruling check exited {r.returncode}", *lines]


def intake(cfg: dict, spec: str, item_id: str, branch: str | None = None, repo: str | None = None,
           personas: dict | None = None, front_end: bool = False) -> list[str]:
    """The problems, the doctor FAILs first (not an ado token FAIL); none means the item now waits at stage 2 for run-next.
    personas: the role map; None reads this repo's, as wb.cli.main does.
    front_end: a wait that is not case 2 is the 1 problem; the owner amends it at the host terminal."""
    state.check_new_id(item_id)
    if branch is not None and not SAFE_VALUE.fullmatch(branch):
        raise UsageError(f"bad branch name {branch!r}")
    check_cmd = ruling_check(cfg)
    spec_path = Path(spec).resolve()
    try:
        data = spec_path.read_bytes()
    except OSError as e:
        raise UsageError(f"cannot read the spec {spec}: {e}") from e
    tr = tracker.make(cfg)
    problems, fields = check(data, cfg["specs"]["max_kb"])
    old = state.load(cfg, item_id) if state.exists(cfg, item_id) else None
    if front_end and old is not None and (why := machine.front_end_refusal(old)):
        return [why]  # a later change of the state is the "changed during intake" refusal under the lock
    if old is not None and old["status"] != "waiting":
        problems.append(f"item {item_id} exists and does not wait for the owner (status {old['status']});"
                        " a new intake replaces the spec of a waiting item only")
    known = repos(cfg)
    # the repository that the item clones: an amendment with no --repo keeps its stored work.url (null: the origin
    # of the code clone), whatever [repos] maps now
    old_doctor = (old["work"] if old else {}) if repo is None else {}
    doctor_repo = repo if repo is not None else old_doctor.get("repo")
    doctor_url = old_doctor.get("url") or None
    doctor_repo = doctor_repo if doctor_url or repo is not None else None
    unknown = f"unknown repository {repo!r}: the config [repos] names {', '.join(known) or 'none'}"
    personas = personas if personas is not None else config.load_personas()
    # intake gives the unknown repository line itself; an ado token FAIL never stops wb: ado.sync gives ado_failed
    problems[:0] = [f"doctor: {p}" for p in doctor.problems(cfg, personas, doctor_repo, url=doctor_url)
                    if p != f"repository: {unknown}" and not p.startswith("ado token: ")]
    if repo is not None and repo not in known:
        problems.append(unknown)
    old_work = old["work"] if old else {}  # a state of before [repos] has no repo and no url: null
    url = known[repo] if repo in known else old_work.get("url")
    folder = work_home(cfg) / item_id
    if old is not None and url != old_work.get("url") and folder.exists():
        problems.append(f"the work folder {folder} exists and clones another repository;"
                        " the owner deletes it by hand before a new repository")
    if problems:
        return problems
    if check_cmd:
        ruling_problems = _run_ruling_check(check_cmd, spec_path)
        if ruling_problems:
            return ruling_problems
    # a new item with no folder has no lock; mcp writes the spec in the folder before the state
    with state.answer_lock(cfg, item_id) if state.item_dir(cfg, item_id).is_dir() else nullcontext():
        cur = state.load(cfg, item_id) if state.exists(cfg, item_id) else None
        if cur != old:  # an approve, an answer or a run saved after the first load
            return [f"item {item_id} changed during intake: run wb intake again"]
        if front_end and cur is not None and (why := machine.front_end_refusal(cur)):
            return [why]  # 2.0 == 2: an equal state can still hold a case that the check refuses
        if run.holder(run.lock_path(cfg, item_id)) is not None:
            return ["a run is active: run wb intake when it stops"]
        st = cur or state.new(item_id)
        machine.keep_approvals(st, data, url == old_work.get("url"), _utc())  # another repository voids it
        st.update(fields)
        st["spec"] = {"path": str(spec_path), "sha256": hashlib.sha256(data).hexdigest()}
        st["work"] = {"folder": str(folder),
                      "branch": branch or (old and old["work"]["branch"]) or f"feature/{item_id}",
                      "base": (cfg.get("work") or {}).get("base") or "main",
                      "repo": repo if repo in known else old_work.get("repo") or "default", "url": url}
        if url != old_work.get("url"):  # the origin, base and push of the old repository: run-next records them again
            st.pop("remote", None)
            st.pop("pushed", None)
        st.update(stage="spec-check", status="running", question=None, retried=False, review_pass={})
        st["records"].pop("free_round", None)  # a free rework of the old build never marks a round of the new one
        st["records"].pop("spec_delta", None)  # a new spec: a full check
        state.save(cfg, st)
    if old is None:
        tr.create(item_id, fields["title"], "In Review")
    else:
        tr.set_state(item_id, "In Review")
    ado.sync(cfg, item_id, "intake")
    ado.business_value(cfg, item_id, fields["value"]["points"])
    return []
