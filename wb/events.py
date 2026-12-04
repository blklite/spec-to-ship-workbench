"""The event lines: 1 JSON line in events.jsonl of the state home at each change of an item.

Each line is {"v": 1, "time", "kind", "item", ...} with each text cut at 200 characters. The kinds and their fields:
wait (case, text, key), step_start (step, stage, role, runner), step_end (step, stage, role, runner, status, seconds,
usd; status is INTERRUPTED in recover and NOT_STARTED when a step did not start; a reviewer or second-reviewer step
with status OK and an outcome adds findings {critical, high, medium, low}: of the finding lines of the reviewer reply,
of the CODE-REVIEW last line of the second reviewer; with findings and a reply that can be read, grades {certain, likely,
unlikely, contrived, ungraded} of its head lines, and the reviewer's adds second_review {total, certain, likely,
unlikely, contrived, not_verified} of its SECOND-REVIEW line; a done third review writes 1 step_end of role third-reviewer
with head, status OK, seconds, usd and findings), step_failed (role, status, reason), builder_fallback (step, runner,
reason), budget_alert (limit), ready (tier), build, intake (value_points, value_category), answer (by, case, key,
minutes), spec_answer (by, points, changes, route, from_sha256, to_sha256) of wb answer at a spec-check stop, after
its answer and wait_end, wait_end (key, minutes, how) with how answer for wb answer, pull-answers and a new intake, approve for case 3
and close for record by-hand, rework (by, round, cause), and free and base on a free round, with cause reviewer,
second-reviewer, third-reviewer, gate or owner and by auto for the automatic move to rework, tier_raise (from, to,
by) of wb approve tier-medium and tier-high, merge (sha, by, done,
repo, tier, pr, ado; and value_points,
value_category, optional value_estimated when the item has a value), gate (repo, head, hosts, result, attempt) of wb record gate, wb deliver
and wb gate, gate_failed (head, passed, failed and at most 20 test ids), closed_by_hand (note), escaped_defect
(source, note), value (value_points, value_category, reason, estimated), value_check (value_points, note), live
(note), deploy (commit, tests, doctor), stop (text, key), ado_failed and ado_held (transition, state, ado_state,
reason; wb/ado.py), ado_state (ado, state), owner_purged (owner, session, reason), ask (case, key, via), and snooze, ack and talk (ref). The
writers are the run-next child, the third-review child, `wb intake`, `wb answer`, `wb approve`, `wb rework`,
`wb pull-answers`, `wb record`, `wb deliver`, `wb gate`, `wb release`, `wb board`, `wb notify` and `wb pester`:
each line is 1 os.write to a file opened with O_APPEND, under the OS lock of state.lock_fd, so 2 processes never mix
their lines. A failed append warns on stderr and never stops wb; append returns False then, for a caller that must not
go on without the line.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys

from runner.step import _utc
from wb import state

FILE = "events.jsonl"
MAX_TEXT = 200


def key(case, text: str) -> str:
    """The key of a wait: the first 16 hex characters of the SHA-256 of the case, 1 line feed and the text."""
    return hashlib.sha256(f"{case}\n{text}".encode("utf-8")).hexdigest()[:16]


def append(cfg: dict, kind: str, item: str, **fields) -> bool:
    line = {"v": 1, "time": _utc(), "kind": kind, "item": item, **fields}
    data = json.dumps({k: v[:MAX_TEXT] if isinstance(v, str) else v for k, v in line.items()}) + "\n"
    try:
        # O_BINARY: no \r\n on Windows
        fd = os.open(state.home(cfg) / FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0),
                     0o600)
        try:
            state.lock_fd(fd)
            try:
                os.write(fd, data.encode("utf-8"))
            finally:
                state.unlock_fd(fd)
        finally:
            os.close(fd)
    except OSError as e:
        print(f"wb: the {kind} event of item {item} was not written: {e}", file=sys.stderr)
        return False
    return True
