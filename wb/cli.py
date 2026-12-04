"""The wb command line (see wb/README.md).

    python -m wb intake <spec> --id <id> [--branch <branch>] [--repo <name>] [--owner <batch> --session <sid> [--run-limit <n>]]
    python -m wb doctor [--repo <name>]
    python -m wb run-next <id> [--foreground]
    python -m wb answer <id> --file <file> [--by <main|owner>]
    python -m wb rework <id> --file <file> --by <main|owner> [--cause <reviewer|second-reviewer|third-reviewer|gate|owner>]
    python -m wb hold <id> (--reason <text> [--after <id2>] | --clear)
    python -m wb approve <id> <merge|live|high> [--head <sha40> (merge and live only)]
    python -m wb approve <id> <tier-medium|tier-high>
    python -m wb status [<id>] [--json]
    python -m wb pages --out <dir> [--answer-url <url>]
    python -m wb pull-answers --queue <dir>
    python -m wb record <id> <pr|gate|merge|follow-up|by-hand> [options]
    python -m wb record <id> live (--open <text> | --done <text>)
    python -m wb record <id> defect --source <id> --note <text>
    python -m wb record <id> value-check --points <1-10> --note <text>
    python -m wb record <id> value --points <1-10> --category <cat> --reason <text> --estimated
    python -m wb value-import <tsv> [--dry-run]
    python -m wb record <id> deploy --commit <sha40> --passed <n> --failed <n> --doctor <ok|fail>
    python -m wb notify
    python -m wb pester
    python -m wb call check
    python -m wb call tick
    python -m wb call test [--say "<text>"]
    python -m wb scratch check
    python -m wb scratch sweep [--dry-run]

Each change appends 1 line to events.jsonl of the state home (wb/events.py): {"v": 1, "time", "kind", "item",
...}, with the kinds wait (case, text, key), step_start (step, stage, role, runner), step_end (step, stage, role,
runner, status, seconds, usd, findings of a review), step_failed (role, status, reason), budget_alert (limit), ready
(tier), build, intake (value_points, value_category), answer (by, case, key, minutes), wait_end (key, minutes, how),
rework (by, round, cause), and free and base on a free round, tier_raise (from, to, by), merge (sha, by, done, repo, tier, pr, ado, optional value_points, value_category,
value_estimated), gate (repo, head, hosts, result, attempt), gate_failed (head, passed, failed, tests), closed_by_hand
(note), escaped_defect (source, note), value (value_points, value_category, reason, estimated), value_check
(value_points, note), live (note), deploy (commit, tests, doctor), ado_state (ado, state), owner_purged (owner,
session, reason), ask (case, key, via), and snooze, ack and talk (ref) of pull-answers. notify runs
notify.command with each push as JSON on stdin; its keys are notify.command, notify.page_url, notify.quiet, notify.digests,
notify.fyi_minutes and notify.remind_hours. pester pushes the waits through notify.command; its keys are
pester.enabled and pester.quiet. call check turns the calls on or off from pester-log.jsonl, call tick places at
most 1 call, call test places 1 test call now; their keys are call.env_file and call.test_gap_seconds. scratch check exits 1 when /tmp, state.home or work.home has fewer
free inodes or MB than [disk] allows; scratch sweep deletes the old idle scratch folders of /tmp of the runner
user, 1 line for each scratch name (then the count of the processes it may not read), and exits 2 when
/proc has no process list.
    python -m wb deliver <id> [--foreground]
    python -m wb gate <id> [--foreground]
    python -m wb review-pr <repo-key> <number> [--foreground]
    python -m wb third-review <id> --head <sha40>
    python -m wb guard-baseline <id>
    python -m wb watch <id> [<id> ...] [--timeout SECONDS]
    python -m wb wait <id> [<id> ...] [--timeout SECONDS]
    python -m wb claim <id> --owner <batch> --session <sid> [--run-limit <n>]
    python -m wb release <id>
    python -m wb board [--all]
    python -m wb board --flagged
    python -m wb deploy <commit>
    python -m wb usage [--since YYYY-MM-DD] [--item <id>]
    python -m wb tokens [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--by item|batch|role|model|day|week]... [--item <id>]
    python -m wb tokens --item <id> --line
    python -m wb tokens import

A usage error (a bad argument, config or state) prints a message on stderr and
exits 2.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import subprocess
import sys

from runner import UsageError, config
from runner.step import _utc
from wb import baseline, board, call, events, intake, machine, notify, pages, pester, phase, pull, run, scratch, state, status
from wb import ado, deliver, deploy, doctor, gate, intake, machine, pages, pull, review_pr, run, runcost, spec_answer, state, status, third, tokens, usage, value_import, watch


def _value_fields(st: dict) -> dict:
    """The value event fields of st, or empty when st has no stored value."""
    val = st.get("value")
    if not isinstance(val, dict) or "points" not in val or "category" not in val:
        return {}
    out = {"value_points": val["points"], "value_category": val["category"]}
    if val.get("estimated") is True:
        out["value_estimated"] = True
    return out


def _intake(args, cfg, personas) -> int:
    ended = None
    if state.ITEM_ID.fullmatch(args.id or "") and state.exists(cfg, args.id):
        try:
            old = state.load(cfg, args.id)
        except UsageError:
            old = None
        if old and old["status"] == "waiting" and isinstance(old.get("question"), dict):
            ended = old["question"]
    problems = intake.intake(cfg, args.spec, args.id, args.branch, args.repo, personas, args.front_end)
    for p in problems:
        print(p)
    if problems:
        print(f"WB: INTAKE REFUSE {args.id} - {len(problems)} problems")
        return 1
    if not intake.ruling_check(cfg):
        print(intake.NO_RULING_CHECK_NOTE)
    print(f"WB: INTAKE OK {args.id}")
    events.append(cfg, "intake", args.id, **_value_fields(state.load(cfg, args.id)))
    if ended is not None:
        machine.answer_event(cfg, args.id, ended, "main")
    if args.owner is not None:
        board.set_owner_at_intake(cfg, args.id, args.owner, args.session, args.run_limit)
    return 0


def _doctor(args, cfg, personas) -> int:
    """It loads the configs itself (main does not): a config that does not load is the config FAIL."""
    try:
        cfg = cfg if isinstance(cfg, dict) else config.load_workbench(cfg)
        personas = personas if isinstance(personas, dict) else config.load_personas(personas)
    except UsageError as e:
        found = [("config", [str(e)])]
    else:
        found = doctor.checks(cfg, personas, args.repo)
    fails = 0
    for name, reasons in found:
        print(f"DOCTOR: ok {name}" if not reasons else "\n".join(f"DOCTOR: FAIL {name}: {r}" for r in reasons))
        fails += len(reasons)
    print(f"DOCTOR: FAIL {fails}" if fails else "DOCTOR: OK")
    return 1 if fails else 0


def result_line(st: dict) -> str:
    if st["status"] == "ready":
        return f"WB: READY {st['id']}"
    q = st["question"]
    return f"WB: WAITING {st['id']} - case {q['case']}: {' '.join(q['text'].split())}"


def _run_next(args, cfg, personas) -> int:
    spec_answer.texts(cfg)  # a bad config value: a usage error before a lock, a log or a child, in both modes
    if args.foreground:  # the detached child; also a run at the terminal
        try:
            st = run.run_locked(cfg, personas, args.id)
        except run.Busy as e:
            print(f"WB: RUN REFUSE {args.id} - {e}")
            return 1
        print(result_line(st))
        return 0
    st = state.load(cfg, args.id)  # a bad id or a missing item is a usage error here, not in the log
    if st["status"] != "running":  # nothing to run: no child
        print(result_line(st))
        return 0
    pid = run.holder(run.lock_path(cfg, args.id))
    if pid is not None:
        print(f"WB: RUN REFUSE {args.id} - {run.Busy(pid)}")
        return 1
    log = run.log_path(cfg, args.id)
    # shortcut: 2 run-next within the start time of the child both print STARTED, and the second child
    # refuses in the log; upgrade if a front end starts runs in a loop
    run.spawn([sys.executable, "-m", "wb", "run-next", args.id, "--foreground"], log)
    print(f"WB: STARTED {args.id} - log {log}")
    return 0


def _deliver(args, cfg, personas) -> int:
    if state.load(cfg, args.id)["records"].get("by_hand"):  # closed by hand: no host test, review or merge chain
        print(f"WB: DELIVER REFUSE {args.id} - closed by hand (wb record by-hand)")
        return 2
    if args.foreground:  # the detached child; also a run at the terminal
        print(f"WB: DELIVER {args.id} {deliver.deliver(cfg, args.id)}")
        return 0
    deliver.check_config(cfg, state.load(cfg, args.id))  # a bad id or a bad type is a usage error here, not in the log
    log = state.item_dir(cfg, args.id) / "deliver.log"
    run.spawn([sys.executable, "-m", "wb", "deliver", args.id, "--foreground"], log)
    print(f"WB: DELIVER {args.id} STARTED - log {log}")
    return 0


def _gate(args, cfg, personas) -> int:
    if args.foreground:  # the detached child; also a run at the terminal
        print(f"WB: GATE {args.id} {gate.gate(cfg, args.id)}")
        return 0
    gate.check_config(cfg, state.load(cfg, args.id))  # a bad id or a bad type is a usage error here, not in the log
    log = state.item_dir(cfg, args.id) / "gate.log"
    run.spawn([sys.executable, "-m", "wb", "gate", args.id, "--foreground"], log)
    print(f"WB: GATE {args.id} STARTED - log {log}")
    return 0


def _review_pr(args, cfg, personas) -> int:
    return review_pr.main(cfg, args.key, args.number, args.foreground)


def _third_review(args, cfg, personas) -> int:
    """The detached child of the ready run-next; also a run at the terminal."""
    r = third.review(cfg, personas, args.id, args.head)
    print(f"WB: THIRD REVIEW {args.id} {args.head[:7]} {r['status']}")
    return 0


def _guard_baseline(args, cfg, personas) -> int:
    """The entry lines of the last guard wait, to copy: no WB line."""
    for line in baseline.helper(cfg, args.id):
        print(line)
    return 0


def _answer(args, cfg, personas) -> int:
    why = machine.answer(cfg, args.id, args.file, args.by, args.front_end)
    if why:
        print(f"WB: ANSWER REFUSE {args.id} - {why}")
        return 1
    print(f"WB: ANSWER OK {args.id}")
    return 0


def _hold(args, cfg, personas) -> int:
    """Queue a wait with a reason, or clear the mark: only question.queued changes, and no tracker call."""
    if args.clear and args.after is not None:
        raise UsageError("hold --clear takes no --after")
    if args.after is not None:
        state.check_id(args.after)
    reason = " ".join((args.reason or "").split())
    state.load(cfg, args.id)  # the usage error of a bad id or a missing state, with no lock
    with state.answer_lock(cfg, args.id):  # an answer that overlaps never loses its save
        st = state.load(cfg, args.id)
        q = st["question"] if isinstance(st.get("question"), dict) else None
        pid = run.holder(run.lock_path(cfg, args.id))
        if st["status"] != "waiting" or q is None:
            why = f"item {args.id} does not wait for the owner (status {st['status']})"
        elif q.get("case") in (3, 4):
            why = f"a case {q['case']} wait is never queued"
        elif pid is not None:
            why = str(run.Busy(pid))
        elif not args.clear and not 1 <= len(reason) <= 200:
            why = "the reason must have 1 to 200 characters"
        else:
            why = None
            if args.clear:
                q.pop("queued", None)
            else:
                q["queued"] = {"reason": reason, "after": args.after}
            state.save(cfg, st)
    if why:
        print(f"WB: HOLD REFUSE {args.id} - {why}")
        return 1
    print(f"WB: HOLD OK {args.id}")
    return 0


REWORK_MAX = 65536  # bytes of a rework answer; wb answer has no limit
REWORK_CAUSES = ("reviewer", "second-reviewer", "third-reviewer", "gate", "owner")


def _rework(args, cfg, personas) -> int:
    """Start 1 rework round of a ready item with the words of the main session or the owner (1 save, no run)."""
    state.load(cfg, args.id)  # the usage error of a bad id or a missing state, with no lock
    free = False
    with state.answer_lock(cfg, args.id):
        st = state.load(cfg, args.id)
        path = run.lock_path(cfg, args.id)
        if deliver.merged(st):
            why = f"item {args.id} is merged ({deliver.merged(st)})"
        elif (st["stage"], st["status"]) != ("delivery", "ready"):
            why = f"item {args.id} is not ready (stage {st['stage']}, status {st['status']})"
        else:
            try:
                fd = run.take(path)  # held to the save: a deliver that starts in between finds no ready item
            except run.Busy as e:
                why = str(e)
            else:
                try:
                    why, free = _rework_move(cfg, args, st)
                finally:
                    run.release(path, fd)
    if why:
        print(f"WB: REWORK REFUSE {args.id} - {why}")
        return 1
    if free:
        print(f"WB: REWORK OK {args.id} free round (gate conflict), rounds used {st['rounds_used']} of"
              f" {st['limits']['rounds']}")
    else:
        print(f"WB: REWORK OK {args.id} round {st['rounds_used'] + 1}")
    return 0


def _rework_move(cfg: dict, args, st: dict) -> tuple[str | None, bool]:
    """The round limit and the answer file, then the move to rework/running; (reason of refusal or None, free)."""
    pushed = st.get("pushed")
    free = bool(pushed and args.cause == "gate"
                and st["records"].get("gate_last") == {"head": pushed, "result": "conflict"})
    if not free and st["rounds_used"] >= st["limits"]["rounds"]:
        return (f"{st['rounds_used']} of {st['limits']['rounds']} rework rounds are used; raising limits.rounds is"
                " the owner's, with his go"), False
    try:
        with open(args.file, "rb") as f:
            data = f.read(REWORK_MAX + 1)
    except OSError as e:
        return f"cannot read the answer {args.file}: {e.strerror}", False
    if len(data) > REWORK_MAX:
        return f"the answer is above {REWORK_MAX} bytes", False
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "the answer is not UTF-8", False
    if not text.strip():
        return "the answer is empty", False
    base_sha = None
    if args.cause == "gate":
        from wb import gate
        label = f"origin/{st['work'].get('base') or '<base>'}"
        try:
            base_sha = gate.refresh_base(cfg, st)
        except deliver.Stop as e:
            return f"the fetch of {label} failed: {e}", False
        except subprocess.TimeoutExpired:
            return f"the fetch of {label} failed: timed out after 600 s", False
        except OSError as e:  # before the token is read: the OS text alone, with no file name
            return f"the fetch of {label} failed: {e.strerror or type(e).__name__}", False
    round_n = st["rounds_used"] if free else st["rounds_used"] + 1
    st.update(stage="rework", review_pass={})
    entry = {"round": round_n, "time": _utc(), "answer": f"{len(st['answers']) + 1:03d}.md", "by": args.by}
    if free:
        st["records"]["free_round"] = True
        entry.update(cause="gate", free=True)
    else:
        st["records"].pop("free_round", None)
    st["records"].setdefault("reworks", []).append(entry)
    machine.store(cfg, st, data, args.by)  # the only save: status running, question null
    cause = args.cause or ("owner" if args.by == "owner" else None)
    extra = {"free": True, "base": base_sha} if free else {}
    events.append(cfg, "rework", st["id"], by=args.by, round=round_n,
                  **({"cause": cause} if cause else {}), **extra)
    return None, free


def _deploy(args, cfg, personas) -> int:
    return deploy.deploy(cfg, args.commit)


def _approve(args, cfg, personas) -> int:
    warn: list[str] = []
    why, sha = machine.approve(cfg, args.id, args.kind, args.head, sys.stdin, sys.stdout, warn)
    if why:
        print(f"WB: APPROVE REFUSE {args.id} - {why}")
        return 1
    print(f"WB: APPROVE OK {args.id} {args.kind} {sha}")
    for w in warn:  # after the OK line: the act is done
        print(f"WB: APPROVE WARN {args.id} - {w}")
    return 0


def _status(args, cfg, personas) -> int:
    if args.id is None:
        if args.json:
            raise UsageError("status --json needs an item id")
        items, others = status.items(cfg), status.others(cfg)
        for st in items:
            st["_phase"] = phase.phase(cfg, st, others)
            print(status.line(st))
        option = machine.option_runner(personas)[0]
        until = option and machine.quota_until(cfg, option)
        if until:
            print(f"quota stop: {option} until {until.astimezone(pages.zone(cfg)):%Y-%m-%d %H:%M %Z}")
        for clause in scratch.low(cfg, factor=2):  # below the warning level: twice a limit of [disk]
            print(f"disk: {clause}")
        print("\n".join(usage.block(cfg, items)))
        return 0
    st = state.load(cfg, args.id)
    st["_phase"] = phase.phase(cfg, st, status.others(cfg))
    print(json.dumps({**status.costs(st), "phase": st["_phase"]}, indent=1) if args.json
          else "\n".join(status.detail(st) + third.lines(cfg, args.id)))
    return 0


def _watch(args, cfg, personas) -> int:
    code, line = watch.watch(cfg, args.ids, timeout=args.timeout)
    print(line)
    return code


def _wait(args, cfg, personas) -> int:
    code, line = watch.wait(cfg, args.ids, timeout=args.timeout)
    print(line)
    return code


def _claim(args, cfg, personas) -> int:
    code, line = board.claim(cfg, args.id, args.owner, args.session, args.run_limit)
    print(line)
    return code


def _release(args, cfg, personas) -> int:
    code, line = board.release(cfg, args.id)
    print(line)
    return code


def _board(args, cfg, personas) -> int:
    for line in board.lines(cfg, show_all=args.all, flagged_only=args.flagged):
        print(line)
    return 0


def _usage(args, cfg, personas) -> int:
    for line in runcost.lines(cfg, args.since, args.item):
        print(line)
    return 0


def _tokens(args, cfg, personas) -> int:
    if args.action == "import":
        if args.since or args.until or args.by or args.item or args.line:
            raise UsageError("tokens import takes no option")
        return tokens.import_(cfg, sys.stdin.buffer)
    if args.line:
        if args.item is None or args.by or args.since or args.until:
            raise UsageError("--line needs --item and takes no --by, --since or --until")
        print(tokens.merge_line(cfg, state.load(cfg, args.item)))
        return 0
    for line in tokens.report(cfg, args.since, args.until, args.by, args.item):
        print(line)
    return 0


def _pages(args, cfg, personas) -> int:
    pages.build(cfg, args.out, args.answer_url, personas)
    return 0


def _pull_answers(args, cfg, personas) -> int:
    answered, refused = pull.pull(cfg, args.queue)
    print(f"PULL: answered={answered} refused={refused}")
    return 0


def _notify(args, cfg, personas) -> int:
    try:
        sent, held, skipped = notify.run(cfg)
    except notify.Busy:
        print("WB: NOTIFY BUSY")
        return 0
    except notify.Failed as e:
        print(f"WB: NOTIFY FAIL {e}")
        return 1
    print(f"WB: NOTIFY sent={sent} held={held} skipped={skipped}")
    return 0


def _pester(args, cfg, personas) -> int:
    try:
        counts = pester.run(cfg)
    except notify.Busy:
        print("WB: PESTER BUSY")
        return 0
    except notify.Failed as e:
        print(f"WB: PESTER FAIL {e}")
        return 1
    print("WB: PESTER OFF" if counts is None else "WB: PESTER sent={} held={}".format(*counts))
    return 0


def _call(args, cfg, personas) -> int:
    if args.say is not None and args.what != "test":
        raise UsageError("call --say: only with test")
    try:
        if args.what == "check":
            print(f"WB: CALL {call.check(cfg)}")
            return 0
        if args.what == "test":
            print(f"WB: CALL TEST sid={call.test(cfg, args.say)}")
            return 0
        placed = call.tick(cfg)
    except notify.Busy:
        print("WB: CALL BUSY")
        return 0
    except notify.Failed as e:
        print(f"WB: CALL FAIL {e}")
        return 1
    except call.TooSoon:
        print("WB: CALL TEST TOO SOON")
        return 1
    print(f"WB: CALL calls={placed}")
    return 0


def _scratch(args, cfg, personas) -> int:
    if args.what == "sweep":
        return scratch.sweep(scratch.TMP, hours=scratch.limits(cfg)["sweep_hours"], dry_run=args.dry_run)
    if args.dry_run:
        raise UsageError("scratch check takes no --dry-run")
    why = scratch.check(cfg)
    print(f"WB: SCRATCH LOW - {why}" if why else "WB: SCRATCH OK")
    return 1 if why else 0


def _arg(pattern: str, what: str, convert=str):
    """An argparse type: a full match of pattern, then convert; a ValueError of convert is a usage error too."""
    def parse(text: str):
        try:
            if re.fullmatch(pattern, text):
                return convert(text)
        except ValueError:
            pass
        raise argparse.ArgumentTypeError(f"{what}, not {text!r}")
    return parse


def _mutants(text: str) -> dict:
    killed, total = map(int, text.split("/"))
    if total < 1 or killed > total:
        raise ValueError(text)
    return {"killed": killed, "total": total}


def _review(text: str) -> dict:
    """The 5 counts of a full CODE-REVIEW line; the 4 severities add to the findings."""
    findings, *severities = map(int, re.findall(r"[0-9]+", text))
    if findings != sum(severities):
        raise ValueError(text)
    return dict(zip(("findings", "critical", "high", "medium", "low"), (findings, *severities)))


def _seconds(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):  # 400 digits give inf
        raise ValueError(text)
    return value


def _utc_time(text: str) -> str:
    dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")  # a date that cannot exist is a ValueError
    return text


def _record(args, cfg, personas) -> int:
    """Add 1 record of the main session to records: the lock and the run.lock refusal of hold."""
    if args.kind == "gate" and (args.second is None) != (args.second_seconds is None):
        raise UsageError("record gate: --second and --second-seconds come together or not at all")
    tag = None
    if args.kind == "defect":
        tag = ado.defect_tag(cfg)
        if not state.exists(cfg, args.source):
            raise UsageError(f"record defect: unknown source item {args.source}")
        if not state.load(cfg, args.source)["records"].get("merge"):
            raise UsageError(f"record defect: source item {args.source} has no merge record")
    if args.kind == "by-hand":
        return _by_hand(args, cfg)
    state.load(cfg, args.id)  # the usage error of a bad id or a missing state, with no lock
    with state.answer_lock(cfg, args.id):
        st = state.load(cfg, args.id)
        pid = run.holder(run.lock_path(cfg, args.id))
        why = str(run.Busy(pid)) if pid is not None else None
        if why is None and args.kind == "live" and not isinstance(st["records"].get("live", []), list):
            why = "records.live is not a list"
        elif why is None and args.kind == "live" and args.done is not None and _open_step(st, args.done) is None:
            why = f"no open live step {args.done!r}"
        elif why is None and args.kind in ("value-check", "value", "deploy") and not st["records"].get("merge"):
            why = f"item {args.id} has no merge record"
        elif (why is None and args.kind == "value" and isinstance(st.get("value"), dict)
              and st["value"].get("estimated") is not True):
            why = f"item {args.id} has a value that is not estimated"
        line = _apply(cfg, args, st) if why is None else None
    if why:
        print(f"WB: RECORD REFUSE {args.id} - {why}")
        return 1
    print(f"WB: RECORD OK {args.id} {args.kind}")
    if line:
        print(line)
    if line and args.kind == "merge":  # after the lock: the network must not hold it
        out = ado.sync(cfg, args.id, "done" if st["records"]["merge"]["done"] == "due" else "ready")
        if out:
            print(f"ADO: {out}")
    elif args.kind == "defect":  # after the lock: the network must not hold it; output and exit code stay
        ado.add_defect_tag(cfg, args.id, tag)
    return 0


def _by_hand(args, cfg) -> int:
    """Close an item that the main session did by hand: ready, with no `ready` event and no chain."""
    note = " ".join((args.note or "").split())
    if not 1 <= len(note) <= 200:
        raise UsageError("record by-hand: the note must have 1 to 200 characters")
    state.load(cfg, args.id)  # the usage error of a bad id or a missing state, with no lock
    with state.answer_lock(cfg, args.id):
        st = state.load(cfg, args.id)
        pid = run.holder(run.lock_path(cfg, args.id))
        if st["records"].get("by_hand"):  # a repeat: no write, before the refusals
            print(f"WB: RECORD OK {args.id} by-hand")
            return 0
        if pid is not None:
            why = str(run.Busy(pid))
        elif not st["records"].get("merge"):
            why = f"item {args.id} has no merge record"
        elif st["tier"] == "High" and not machine.high_approved(st):  # the build gate: bound to the spec
            why = f"item {args.id} is High tier with no high approval"
        else:
            ended = st["question"] if st["status"] == "waiting" and isinstance(st.get("question"), dict) else None
            st["records"]["by_hand"] = {"note": note, "time": _utc()}
            st.update(stage="delivery", status="ready", question=None)
            state.save(cfg, st)
            events.append(cfg, "closed_by_hand", args.id, note=note)
            if ended is not None:
                machine.wait_end(cfg, args.id, ended, "close")
            print(f"WB: RECORD OK {args.id} by-hand")
            return 0
    print(f"WB: RECORD REFUSE {args.id} - {why}")
    return 2


def _apply(cfg: dict, args, st: dict) -> str | None:
    """Add the record of args and save the state, then its event: the side effects of 1 record, for `wb record`
    and `wb deliver`. The caller holds the answer lock. The line to print after the record: DONE or NOTE, or None."""
    merge = st["records"].get("merge") or {}
    was_due = merge.get("done") == "due"
    if not _add(args, st):
        return None
    line = None
    if args.kind == "merge":
        done = st["records"]["merge"]["done"] = _done(st)
        line = f"DONE: due ADO #{st['id']}" if done == "due" else f"DONE: owner ({done[len('owner: '):]})"
    elif args.kind == "live" and args.open is not None and was_due:
        merge["done"] = "owner: an open live step"
        line = f"NOTE: item {st['id']} was Done-due; set ADO back to the owner"
    elif args.kind == "gate":
        attempt = _gate_attempt(st)
    state.save(cfg, st)
    if args.kind == "merge":
        events.append(cfg, "merge", st["id"], sha=args.sha, by=args.by, done=done, repo=deliver.repo_key(st),
                      tier=st["tier"], pr=(st["records"].get("pr") or {}).get("number"),
                      ado=int(st["id"]) if re.fullmatch(r"[1-9][0-9]*", st["id"]) else None, **_value_fields(st))
    elif args.kind == "gate":  # wb gate passes the counts of each host; wb record and wb deliver have the total
        total = {"total": {"passed": args.host_passed, "failed": args.host_failed}}
        _gate_event(cfg, st, getattr(args, "hosts", None) or total, "fail" if args.host_failed else "pass", attempt)
    elif args.kind == "live" and args.done is not None:
        events.append(cfg, "live", st["id"], note=args.done)
    elif args.kind == "deploy":
        deploy = st["records"]["deploys"][-1]
        events.append(cfg, "deploy", st["id"], commit=deploy["commit"], tests=deploy["tests"], doctor=deploy["doctor"])
    elif args.kind == "defect":
        events.append(cfg, "escaped_defect", st["id"], source=args.source, note=args.note)
    elif args.kind == "value-check":
        events.append(cfg, "value_check", st["id"], value_points=args.points, note=args.note)
    elif args.kind == "value":
        events.append(cfg, "value", st["id"], value_points=args.points, value_category=args.category,
                      reason=args.reason, estimated=True)
    return line


def _gate_attempt(st: dict) -> int:
    """The attempt of the pushed head: 1 more than the last one in records.gate_attempts, which keeps it."""
    tries = st["records"].setdefault("gate_attempts", {})
    head = st.get("pushed") or ""
    tries[head] = tries.get(head, 0) + 1
    return tries[head]


def _gate_event(cfg: dict, st: dict, hosts: dict, result: str, attempt: int) -> None:
    events.append(cfg, "gate", st["id"], repo=deliver.repo_key(st), head=st.get("pushed") or None, hosts=hosts,
                  result=result, attempt=attempt)


def _done(st: dict) -> str:
    """`due` when the main session sets ADO Done at the merge, else `owner: <the first reason>`."""
    if not re.fullmatch(r"[1-9][0-9]*", st["id"]):
        return "owner: a part id"
    if st.get("tier") not in ("Low", "Medium"):
        return "owner: High tier"
    try:
        with open(st["spec"]["path"], encoding="utf-8") as f:
            live = intake.live_steps(f.read())
    except (OSError, UnicodeDecodeError, KeyError, TypeError):
        return "owner: the spec is gone"
    if live is None:
        return "owner: no Live steps line"
    if live:
        return "owner: live steps in the spec"
    steps = st["records"].get("live")
    if isinstance(steps, list) and any(isinstance(x, dict) and x.get("done") is None for x in steps):
        return "owner: an open live step"
    return "due"


def _add(args, st: dict) -> bool:
    """Add the record of args to the state; False when it changes nothing."""
    rec = st["records"]
    if args.kind == "pr":
        rec["pr"] = {"number": args.number, "time": _utc()}
    elif args.kind == "gate":
        rec.setdefault("gates", []).append({
            "head": st.get("pushed"), "time": _utc(), "host": {"passed": args.host_passed, "failed": args.host_failed},
            "result": "fail" if args.host_failed else "pass",
            "review": args.review, "reviewer": args.reviewer, "mutants": args.mutants,
            "second": None if args.second is None else {**args.second, "seconds": args.second_seconds}})
    elif args.kind == "merge":
        rec["merge"] = {"sha": args.sha, "time": args.time or _utc(), "by": args.by}
    elif args.kind == "live" and args.open is not None:
        rec.setdefault("live", []).append({"text": args.open, "time": _utc(), "done": None})
    elif args.kind == "live":
        _open_step(st, args.done)["done"] = _utc()
    elif args.kind == "defect":
        rec.setdefault("defects", []).append({"source": args.source, "note": args.note, "time": _utc()})
    elif args.kind == "value-check":
        rec.setdefault("value_checks", []).append({"points": args.points, "note": args.note, "time": _utc()})
    elif args.kind == "deploy":
        rec.setdefault("deploys", []).append({"commit": args.commit, "tests": {"passed": args.passed,
                                                                             "failed": args.failed},
                                              "doctor": args.doctor, "time": _utc()})
    elif args.kind == "value":
        new = {"points": args.points, "category": args.category, "reason": args.reason, "estimated": True}
        cur = st.get("value")
        if (isinstance(cur, dict) and cur.get("estimated") is True
                and (cur.get("points"), cur.get("category"), cur.get("reason"))
                == (args.points, args.category, args.reason)):
            return False
        st["value"] = new
    elif args.item in rec.setdefault("follow_ups", []):
        return False
    else:
        rec["follow_ups"].append(args.item)
    return True


def _open_step(st: dict, text: str) -> dict | None:
    """The first live step of the item with this text and no done time, else None."""
    live = st["records"].get("live")
    return next((x for x in live if isinstance(x, dict) and x.get("text") == text and x.get("done") is None),
                None) if isinstance(live, list) else None


def _text(text: str) -> str:
    """The text of a live step: white space joined, 1 to 200 characters."""
    text = " ".join(text.split())
    if not 1 <= len(text) <= 200:
        raise argparse.ArgumentTypeError("the text must have 1 to 200 characters")
    return text


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m wb", description="The stage machine of the workbench.")
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("value-import", help="import estimated Values from a TSV into wb and ADO")
    p.add_argument("tsv")
    p.add_argument("--dry-run", action="store_true", help="check the rows and ADO items without writing")
    p.set_defaults(fn=value_import.command)
    p = sub.add_parser("intake", help="check a spec and start the item at stage 2")
    p.add_argument("spec")
    p.add_argument("--id", required=True)
    p.add_argument("--branch")
    p.add_argument("--repo", help="a name of [repos] in the config; default: the origin of the runner clone")
    owner_name = _arg(board.NAME.pattern, "1 to 64 letters, digits, ., _ and - (starting with a letter or digit)")
    run_limit = _arg(board.LIMIT.pattern, "a whole number from 1 to 99", int)
    p.add_argument("--owner", type=owner_name, help="the batch that owns the item")
    p.add_argument("--session", type=owner_name, help="the main session id that owns the item")
    p.add_argument("--run-limit", type=run_limit, help="the run limit of the batch (1 to 99)")
    p.add_argument("--front-end", action="store_true", help="refuse a wait that the owner clears at the host terminal")
    p.set_defaults(fn=_intake)
    p = sub.add_parser("doctor", help="check the setup of the host: config, runners, repository, push token, state"
                                      " home; it changes nothing")
    p.add_argument("--repo", help="a name of [repos] in the config; default: the origin of the runner clone")
    p.set_defaults(fn=_doctor)
    p = sub.add_parser("run-next", help="start a detached run of steps until the item waits or is ready")
    p.add_argument("id")
    p.add_argument("--foreground", action="store_true", help="run here, not detached (the detached run uses it)")
    p.set_defaults(fn=_run_next)
    p = sub.add_parser("answer", help="store the owner's answer and set the item running")
    p.add_argument("id")
    p.add_argument("--file", required=True)
    p.add_argument("--by", default="owner", choices=("main", "owner"), help="the owner (default), or the main session")
    p.add_argument("--front-end", action="store_true", help="refuse a wait that the owner clears at the host terminal")
    p.set_defaults(fn=_answer)
    p = sub.add_parser("hold", help="queue a wait below the owner's work, with a reason; --clear ends it")
    p.add_argument("id")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--reason", help="1 to 200 characters, white space joined")
    g.add_argument("--clear", action="store_true", help="remove the queued mark")
    p.add_argument("--after", help="the id of the item that the wait waits for")
    p.set_defaults(fn=_hold)
    p = sub.add_parser("rework", help="start 1 rework round of a ready item with the words of the main session or"
                                      " the owner; it starts no run")
    p.add_argument("id")
    p.add_argument("--file", required=True, help=f"the answer: UTF-8, not blank, at most {REWORK_MAX} bytes")
    p.add_argument("--by", required=True, choices=("main", "owner"), help="the main session, or the owner")
    p.add_argument("--cause", choices=REWORK_CAUSES, help="what asks for the rework; default: owner with --by owner,"
                                                          " none with --by main")
    p.set_defaults(fn=_rework)
    p = sub.add_parser("approve", help="the owner approves a merge, a live write or a High tier item,"
                                         " or raises the tier of an item")
    p.add_argument("id")
    p.add_argument("kind", choices=machine.APPROVALS)
    p.add_argument("--head", help="merge and live only: 40 hex characters; default: the last head of the item,"
                                  " which a given head must equal")
    p.set_defaults(fn=_approve)
    p = sub.add_parser("status", help="1 line for each item, or the detail of 1 item")
    p.add_argument("id", nargs="?")
    p.add_argument("--json", action="store_true", help="dollars, tokens and seconds by stage and by role")
    p.set_defaults(fn=_status)
    p = sub.add_parser("pages", help="write read-only HTML pages of the state and the results")
    p.add_argument("--out", required=True, help="the folder of the pages; empty, or from an earlier build; it is replaced after a full build")
    p.add_argument("--answer-url", help="the target of an answer form on each wait that has options")
    p.set_defaults(fn=_pages)
    p = sub.add_parser("pull-answers", help="answer case 2 waits from the files of the answer forms")
    p.add_argument("--queue", required=True, help="the folder of the answer files")
    p.set_defaults(fn=_pull_answers)
    p = sub.add_parser("record", help="the main session records a pull request, a gate, a merge, a follow-up, a close by"
                                     " hand, a live step, an escaped defect, a value check, an estimated value or a"
                                     " deploy")
    p.add_argument("id")
    p.set_defaults(fn=_record)
    kinds = p.add_subparsers(dest="kind", required=True,
                             metavar="<pr|gate|merge|follow-up|by-hand|live|defect|value-check|value|deploy>")
    k = kinds.add_parser("pr", help="the pull request of the item; a new record replaces the old")
    k.add_argument("--number", required=True, type=_arg(r"[1-9][0-9]{0,8}", "1 to 9 digits with no leading 0", int))
    count = _arg(r"[0-9]+", "a count: ASCII digits only", int)
    review = _arg(machine.CODE_REVIEW_LINE.pattern, "a full CODE-REVIEW line whose 4 counts add to the findings",
                  _review)
    k = kinds.add_parser("gate", help="the result of the gate at the pushed head; each gate adds 1 entry")
    k.add_argument("--host-passed", required=True, type=count)
    k.add_argument("--host-failed", required=True, type=count)
    k.add_argument("--review", required=True, type=review, help='"CODE-REVIEW: ..." of the code review')
    k.add_argument("--reviewer", required=True, choices=("CLOSE", "REWORK"))
    k.add_argument("--mutants", required=True, type=_arg(r"[0-9]+/[0-9]+", "K/N with N 1 or more, K at most N",
                                                         _mutants), help="K/N: killed of total")
    k.add_argument("--second", type=review, help='"CODE-REVIEW: ..." of the second review')
    k.add_argument("--second-seconds", type=_arg(r"([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?",
                                                 "seconds: a finite number of 0 or more (digits, an optional fraction,"
                                                 " an optional exponent)", _seconds),
                   help="a finite number of 0 or more (digits, an optional fraction, an optional exponent)")
    k = kinds.add_parser("merge", help="the merge of the pull request; a new record replaces the old")
    k.add_argument("--sha", required=True, type=_arg(r"[0-9A-Fa-f]{40}", "40 hex characters, stored in lower case",
                                                     str.lower), help="40 hex characters, stored in lower case")
    k.add_argument("--time", type=_arg(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z",
                                       "a time YYYY-MM-DDTHH:MM:SSZ", _utc_time), help="default: now")
    k.add_argument("--by", required=True, choices=("main", "owner"), help="the main session, or the owner")
    k = kinds.add_parser("follow-up", help="an item that follows from this one; a known item changes nothing")
    k.add_argument("--item", required=True, type=_arg(state.ITEM_ID.pattern, "an item id: letters, digits, - and _"))
    k = kinds.add_parser("by-hand", help="close an item that the main session did by hand: ready, no chain")
    k.add_argument("--note", required=True, help="1 to 200 characters, white space joined")
    k = kinds.add_parser("live", help="a live step after the merge: --open adds it, --done closes the open step of the"
                                      " same text")
    g = k.add_mutually_exclusive_group(required=True)
    g.add_argument("--open", type=_text, help="1 to 200 characters, white space joined")
    g.add_argument("--done", type=_text, help="the text of an open live step")
    k = kinds.add_parser("defect", help="an escaped defect from a merged source item; each call adds 1 entry")
    k.add_argument("--source", required=True, type=_arg(state.ITEM_ID.pattern, "an item id: letters, digits, - and _"),
                   help="the merged item id that the defect came from")
    k.add_argument("--note", required=True, type=_text, help="1 to 200 characters, white space joined")
    points = _arg(r"10|[1-9]", "a whole number from 1 to 10", int)
    k = kinds.add_parser("value-check", help="a post-merge value check of the item; each call adds 1 entry")
    k.add_argument("--points", required=True, type=points, help="1 to 10")
    k.add_argument("--note", required=True, type=_text, help="1 to 200 characters, white space joined")
    k = kinds.add_parser("value", help="store an estimated Value on a merged item; an exact repeat changes nothing")
    k.add_argument("--points", required=True, type=points, help="1 to 10")
    k.add_argument("--category", required=True, choices=intake.VALUE_CATEGORIES, help="the value category")
    k.add_argument("--reason", required=True, type=_text, help="1 to 200 characters, white space joined")
    k.add_argument("--estimated", required=True, action="store_true", help="mark the Value as estimated")
    k = kinds.add_parser("deploy", help="a deploy of the merged item; each call adds 1 entry")
    k.add_argument("--commit", required=True, type=_arg(r"[0-9A-Fa-f]{40}", "40 hex characters, stored in lower case",
                                                        str.lower), help="40 hex characters, stored in lower case")
    k.add_argument("--passed", required=True, type=count, help="the passed tests of the deploy")
    k.add_argument("--failed", required=True, type=count, help="the failed tests of the deploy")
    k.add_argument("--doctor", required=True, choices=("ok", "fail"), help="the result of wb doctor")
    p = sub.add_parser("notify", help="send the new event lines to notify.command; a cron job runs it each 2 minutes")
    p.set_defaults(fn=_notify)
    p = sub.add_parser("pester", help="push the owner while an item waits; a cron job runs it each 5 minutes")
    p.set_defaults(fn=_pester)
    p = sub.add_parser("call", help="check: turn the calls on or off, each day; tick: place at most 1 call, each 5"
                                    " minutes; test: place 1 test call now")
    p.add_argument("what", choices=("check", "tick", "test"))
    p.add_argument("--say", help="test: the text of the call, 1 to 300 characters")
    p.set_defaults(fn=_call)
    p = sub.add_parser("scratch", help="check: the free inodes and space of [disk]; sweep: delete the old idle"
                                       " scratch folders of /tmp of the runner user")
    p.add_argument("what", choices=("check", "sweep"))
    p.add_argument("--dry-run", action="store_true", help="sweep: print would delete and delete nothing")
    p.set_defaults(fn=_scratch)
    p = sub.add_parser("deliver", help="start a detached run of the chain after ready: the host test, the reviews,"
                                       " the gate, the merge and ADO")
    p.add_argument("id")
    p.add_argument("--foreground", action="store_true", help="run here, not detached (the detached run uses it)")
    p.set_defaults(fn=_deliver)
    p = sub.add_parser("gate", help="start a detached gate of a ready item: the test merge of the base, the suite on"
                                    " each test host, and the gate record; it merges and pushes nothing")
    p.add_argument("id")
    p.add_argument("--foreground", action="store_true", help="run here, not detached (the detached run uses it)")
    p.set_defaults(fn=_gate)
    p = sub.add_parser("review-pr", help="start a detached read-only review of a pull request of another user; it"
                                         " writes a draft comment and nothing to GitHub")
    p.add_argument("key", help="a name of [repos] in the config")
    p.add_argument("number", help="the number of the pull request")
    p.add_argument("--foreground", action="store_true", help="run here, not detached (the detached run uses it)")
    p.set_defaults(fn=_review_pr)
    p = sub.add_parser("third-review", help="the detached third review of a ready head, which run-next starts; it"
                                            " writes no state")
    p.add_argument("id")
    p.add_argument("--head", required=True, type=_arg(r"[0-9a-f]{40}", "40 hex characters in lower case"))
    p.set_defaults(fn=_third_review)
    p = sub.add_parser("guard-baseline", help="print the baseline entries of the hits of the last guard wait;"
                                              " it writes nothing")
    p.add_argument("id")
    p.set_defaults(fn=_guard_baseline)
    p = sub.add_parser("watch", help="block until 1 item leaves running, or until --timeout")
    p.add_argument("ids", nargs="+", metavar="id")
    p.add_argument("--timeout", default=watch.DEFAULT_TIMEOUT,
                   help=f"seconds to wait (default: {watch.DEFAULT_TIMEOUT})")
    p.set_defaults(fn=_watch)
    p = sub.add_parser("wait", help="block until 1 named item changes stage, status or closed state, or until --timeout")
    p.add_argument("ids", nargs="+", metavar="id")
    p.add_argument("--timeout", default=None, help="whole seconds to wait (default: wait.default_seconds)")
    p.set_defaults(fn=_wait)
    p = sub.add_parser("claim", help="set or move the owner of an item")
    p.add_argument("id")
    p.add_argument("--owner", required=True, type=owner_name, help="the batch that owns the item")
    p.add_argument("--session", required=True, type=owner_name, help="the main session id that owns the item")
    p.add_argument("--run-limit", type=run_limit, help="the run limit of the batch (1 to 99)")
    p.set_defaults(fn=_claim)
    p = sub.add_parser("release", help="remove the owner of an item")
    p.add_argument("id")
    p.set_defaults(fn=_release)
    p = sub.add_parser("board", help="show the active managed items, batches and run totals")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--all", action="store_true", help="also show items purged in the last 7 days")
    g.add_argument("--flagged", action="store_true", help="show only flagged managed items")
    p.set_defaults(fn=_board)
    p = sub.add_parser("deploy", help="bring the runner clone to a commit of origin/main, then run wb doctor and the"
                                      " changed test files")
    p.add_argument("commit", help="7 to 40 hex characters")
    p.set_defaults(fn=_deploy)
    p = sub.add_parser("usage", help="tokens, cost and time per role from the run folders; it writes nothing")
    p.add_argument("--since", metavar="YYYY-MM-DD", help="only runs whose counters start (UTC) is on or after it")
    p.add_argument("--item", metavar="<id>", help="only the runs of this item")
    p.set_defaults(fn=_usage)
    p = sub.add_parser("tokens", help="the tokens and usd of the runs and the registered sessions; import: append the"
                                      " session records of stdin")
    p.add_argument("action", nargs="?", choices=["import"], help="append the session records of stdin")
    p.add_argument("--since", metavar="YYYY-MM-DD", help="only records of this UTC day or later")
    p.add_argument("--until", metavar="YYYY-MM-DD", help="only records of this UTC day or earlier")
    p.add_argument("--by", action="append", choices=tokens.GROUPS, help="1 table for each; default: all 6")
    p.add_argument("--item", metavar="<id>", help="only the runs of this item")
    p.add_argument("--line", action="store_true", help="with --item: the token line of its merge comment")
    p.set_defaults(fn=_tokens)
    return ap


def main(argv: list[str] | None = None, *, cfg=None, personas=None) -> int:
    """cfg and personas: dicts, or None for this repo's config (the local file first)."""
    args = parser().parse_args(argv)
    if args.fn is _doctor:
        return _doctor(args, cfg, personas)
    try:
        if args.command == "intake":
            board.check_owner_args(args.owner, args.session, args.run_limit)
        cfg = cfg if isinstance(cfg, dict) else config.load_workbench(cfg)
        intake.repos(cfg)
        personas = personas if isinstance(personas, dict) else config.load_personas(personas)
        config.check_small_runner(cfg, personas)
        config.check_option_runner(cfg, personas)
        config.check_low_runner(cfg, personas)
        board.touch_command(cfg, args)
        return args.fn(args, cfg, personas)
    except UsageError as e:
        print(f"wb: {e}", file=sys.stderr)
        return 2
