"""`wb tokens`, the token report of the wb runs and the Meeseeks sessions.

The counters and the session records are fakes: 2 items, 2 batches, 2 step roles and 2 models over 2 ISO weeks
(2026-W47 and 2026-W48), and 2 session records. Item 12 has no owner.json: its batch is the owner of its newest
owner_purged event.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import re
import tomllib

import pytest

from conftest import ROOT
from test_wb_deliver import MERGE_SHA, Item
from test_wb_notify import CHI, NOTIFY, PAGE
from wb import events, notify, pages, state, tokens
from wb.cli import main
from wb_fakes import make_cfg

RUNS = [  # item, run folder, start, model, input, output, cache read, cache write, usd
    ("11", "001-builder", "2026-11-16T10:00:00Z", "m-a", 100, 10, 1000, 50, 1.0),
    ("11", "002-reviewer", "2026-11-18T10:00:00Z", "m-b", 200, 20, 2000, 60, 2.0),
    ("12", "001-builder", "2026-11-24T10:00:00Z", "m-a", 300, 30, 3000, 70, 3.0),
    ("12", "002-reviewer", "2026-11-29T23:00:00Z", "m-b", 400, 40, 4000, 80, 4.0),
]
S1 = {"sessionId": "S1", "timestamp": "2026-11-17T08:00:00Z", "id": "msg_1", "model": "m-a", "batch": "alpha",
      "role": "main", "input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 10000,
      "cache_creation_input_tokens": 500, "usd": 5.0}
S2_NO_DATA = {"sessionId": "S2", "timestamp": "2026-11-25T08:00:00Z", "model": "-", "batch": "beta", "role": "batch"}
S1_NO_DATA = {**S2_NO_DATA, "sessionId": "S1"}  # S1 has a usage record: this one drops out
HEAD = "runs\tsessions\tno-data\tinput\toutput\tcache-read\tcache-write\tusd"
TABLES = {
    "item": ["-\t0\t2\t1\t1,000\t100\t10,000\t500\t5.00",
             "11\t2\t0\t0\t300\t30\t3,000\t110\t3.00",
             "12\t3\t0\t1\t700\t70\t7,000\t150\t7.00"],
    "batch": ["alpha\t2\t1\t0\t1,300\t130\t13,000\t610\t8.00",
              "beta\t3\t1\t2\t700\t70\t7,000\t150\t7.00"],
    "role": ["batch\t0\t1\t1\t0\t0\t0\t0\t0.00",
             "builder\t3\t0\t1\t400\t40\t4,000\t120\t4.00",
             "main\t0\t1\t0\t1,000\t100\t10,000\t500\t5.00",
             "reviewer\t2\t0\t0\t600\t60\t6,000\t140\t6.00"],
    "model": ["-\t0\t1\t1\t0\t0\t0\t0\t0.00",
              "m-a\t3\t1\t1\t1,400\t140\t14,000\t620\t9.00",
              "m-b\t2\t0\t0\t600\t60\t6,000\t140\t6.00"],
    "day": ["2026-11-16\t1\t0\t0\t100\t10\t1,000\t50\t1.00",
            "2026-11-17\t0\t1\t0\t1,000\t100\t10,000\t500\t5.00",
            "2026-11-18\t1\t0\t0\t200\t20\t2,000\t60\t2.00",
            "2026-11-24\t2\t0\t1\t300\t30\t3,000\t70\t3.00",
            "2026-11-25\t0\t1\t1\t0\t0\t0\t0\t0.00",
            "2026-11-29\t1\t0\t0\t400\t40\t4,000\t80\t4.00"],
    "week": ["2026-W47\t2\t1\t0\t1,300\t130\t13,000\t610\t8.00",
             "2026-W48\t3\t1\t2\t700\t70\t7,000\t150\t7.00"],
}


def counters(cfg, item_id: str, run: str, values: dict) -> None:
    folder = state.home(cfg) / item_id / "runs" / run
    folder.mkdir(parents=True)
    (folder / "counters.json").write_text(json.dumps(values), encoding="utf-8")


def write_runs(cfg) -> None:
    for item_id, run, start, model, i, o, cr, cw, usd in RUNS:
        counters(cfg, item_id, run, {"model": model, "start": start, "input_tokens": i, "output_tokens": o,
                                     "cache_read_tokens": cr, "cache_write_tokens": cw, "usd": usd, "seconds": 9})
    counters(cfg, "12", "003-builder", {"model": "m-a", "start": "2026-11-24T11:00:00Z"})  # no tokens: no data


@pytest.fixture
def home(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    for key in ("weekly_day", "weekly_time"):  # the code defaults, Monday 07:00, not the slot of make_cfg
        cfg["tokens"].pop(key, None)
    write_runs(cfg)
    (state.home(cfg) / "11" / "owner.json").write_text(json.dumps(
        {"batch": "alpha", "session": "s-a", "limit": None, "active": "2026-11-29T00:00:00Z"}), encoding="utf-8")
    for owner, t in (("gamma", "2026-11-20T00:00:00Z"), ("beta", "2026-11-30T00:00:00Z")):  # the newest wins
        monkeypatch.setattr(events, "_utc", lambda t=t: t)
        events.append(cfg, "owner_purged", "12", owner=owner, session="s-b", reason="merged")
    sessions(cfg, S1, S2_NO_DATA, S1_NO_DATA)
    return cfg, personas


def sessions(cfg, *records) -> None:
    path = tokens.settings(cfg)["sessions_file"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.writelines(json.dumps(r) + "\n" for r in records)


def wb(cfg, personas, capsys, *argv) -> tuple[int, str, str]:
    code = main(["tokens", *argv], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    return code, out, err


def table(out: str, by: str) -> list[str]:
    block = next(b for b in out.split("\n\n") if b.startswith(by + "\t"))
    head, *rows = block.strip("\n").split("\n")
    assert head == f"{by}\t{HEAD}"
    return rows


# AC 1: the report


def test_the_6_groupings(home, capsys):
    code, out, err = wb(*home, capsys)
    assert code == 0 and err == ""
    assert [b.split("\t", 1)[0] for b in out.split("\n\n")] == list(tokens.GROUPS)
    for by, rows in TABLES.items():
        assert table(out, by) == rows, by


def test_by_and_since_until(home, capsys):
    code, out, _ = wb(*home, capsys, "--by", "item", "--by", "batch", "--since", "2026-11-18", "--until", "2026-11-24")
    assert code == 0
    assert out == "\n".join([f"item\t{HEAD}", "11\t1\t0\t0\t200\t20\t2,000\t60\t2.00",
                             "12\t2\t0\t1\t300\t30\t3,000\t70\t3.00", "",
                             f"batch\t{HEAD}", "alpha\t1\t0\t0\t200\t20\t2,000\t60\t2.00",
                             "beta\t2\t0\t1\t300\t30\t3,000\t70\t3.00"]) + "\n"
    _, out, _ = wb(*home, capsys, "--by", "week", "--since", "2026-11-23")  # inclusive: the 23rd has no run
    assert out == f"week\t{HEAD}\n" + TABLES["week"][1] + "\n"
    _, out, _ = wb(*home, capsys, "--by", "day", "--until", "2026-11-17")
    assert out == f"day\t{HEAD}\n" + "\n".join(TABLES["day"][:2]) + "\n"


def test_item_limits_the_report_to_its_runs(home, capsys):
    _, out, _ = wb(*home, capsys, "--item", "11", "--by", "role")
    assert out == f"role\t{HEAD}\nbuilder\t1\t0\t0\t100\t10\t1,000\t50\t1.00\nreviewer\t1\t0\t0\t200\t20\t2,000\t60\t2.00\n"


@pytest.mark.parametrize("argv", [["--since", "2026-13-01"], ["--until", "26-11-01"], ["--by", "tier"],
                                  ["--line"], ["--item", "11", "--line", "--by", "item"],
                                  ["--item", "11", "--line", "--since", "2026-11-01"], ["import", "--by", "item"]])
def test_a_bad_argument_is_a_usage_error(home, capsys, argv):
    try:
        code, _, err = wb(*home, capsys, *argv)
    except SystemExit as e:  # argparse: a --by that is not a grouping
        code, err = e.code, capsys.readouterr().err
    assert code == 2
    assert ("--line needs --item and takes no --by, --since or --until" in err) == ("--line" in argv and "import" not in argv)


# AC 2: no data


def test_no_data_counts_and_changes_no_sum(home, capsys):
    cfg, personas = home
    before = wb(cfg, personas, capsys, "--by", "batch")[1]
    counters(cfg, "11", "003-builder", {"model": "m-a", "start": "2026-11-16T11:00:00Z", "input_tokens": 5,
                                        "output_tokens": 5, "cache_read_tokens": 5, "cache_write_tokens": 5})  # no usd
    sessions(cfg, {**S2_NO_DATA, "sessionId": "S3", "batch": "alpha"})
    after = wb(cfg, personas, capsys, "--by", "batch")[1]
    assert table(before, "batch")[0] == "alpha\t2\t1\t0\t1,300\t130\t13,000\t610\t8.00"
    assert table(after, "batch")[0] == "alpha\t3\t2\t2\t1,300\t130\t13,000\t610\t8.00"
    assert table(after, "batch")[1] == table(before, "batch")[1]


# AC 4: import


def run_import(cfg, personas, capsys, monkeypatch, *records) -> tuple[int, str, str]:
    data = "".join(r if isinstance(r, str) else json.dumps(r) + "\n" for r in records).encode("utf-8")
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data)))
    return wb(cfg, personas, capsys, "import")


def stored(cfg) -> list[dict]:
    return [json.loads(x) for x in tokens.settings(cfg)["sessions_file"].read_text(encoding="utf-8").splitlines()]


def test_import_adds_a_record_once(tmp_path, capsys, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    cfg["tokens"]["sessions_file"] = str(tmp_path / "s" / "sessions.jsonl")
    assert run_import(cfg, personas, capsys, monkeypatch, S1, S2_NO_DATA, S1) == \
        (0, "TOKENS IMPORT: added=2 duplicate=1 refused=0\n", "")
    assert run_import(cfg, personas, capsys, monkeypatch, {**S1, "usd": 9.0}, S2_NO_DATA) == \
        (0, "TOKENS IMPORT: added=0 duplicate=2 refused=0\n", "")
    assert stored(cfg) == [S1, S2_NO_DATA]  # the first copy stays
    assert (tmp_path / "s" / "sessions.jsonl").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("bad,why", [
    ({**S1, "content": "x"}, "a field that a usage record does not have"),
    ({**S1, "input_tokens": -1}, "a number must be finite and not negative"),
    ({**S1, "usd": "1"}, "a number must be finite and not negative"),
    ({**S1, "output_tokens": True}, "a number must be finite and not negative"),
    ({**S1, "role": "builder"}, "role must be 1 of main, batch, runner"),
    ({**S1, "batch": "a b"}, "batch must be a batch name"),
    ({**S1, "sessionId": "../x"}, "sessionId must be an id"),
    ({**S1, "timestamp": "yesterday"}, "timestamp must be an ISO time in UTC"),
    ({**S1, "model": 7}, "model must be 1 to 100 printable ASCII characters"),
    ({k: v for k, v in S1.items() if k != "cache_read_input_tokens"}, "a message id needs the 4 token numbers"),
    ({**S2_NO_DATA, "usd": 1.0}, "numbers need a message id"),
    ("not json\n", "not a JSON object"),
])
def test_import_refuses_a_bad_line_whole(tmp_path, capsys, monkeypatch, bad, why):
    cfg, personas = make_cfg(tmp_path)
    cfg["tokens"]["sessions_file"] = str(tmp_path / "sessions.jsonl")
    assert run_import(cfg, personas, capsys, monkeypatch, S2_NO_DATA, bad, S1) == (
        1, "TOKENS IMPORT: added=2 duplicate=0 refused=1\n", f"wb: tokens import: stdin line 2 refused: {why}\n")
    assert stored(cfg) == [S2_NO_DATA, S1]


def test_a_larger_snapshot_of_a_streamed_message_counts(tmp_path, capsys, monkeypatch):
    """Rework 1: push can send a message while its usage still grows; the larger later snapshot is kept."""
    cfg, personas = make_cfg(tmp_path)
    cfg["tokens"]["sessions_file"] = str(tmp_path / "sessions.jsonl")
    partial = {**S1, "output_tokens": 40, "usd": 4.4}
    assert run_import(cfg, personas, capsys, monkeypatch, partial)[1] == "TOKENS IMPORT: added=1 duplicate=0 refused=0\n"
    assert run_import(cfg, personas, capsys, monkeypatch, S1, partial)[1] == \
        "TOKENS IMPORT: added=1 duplicate=1 refused=0\n"  # the full snapshot is added; the partial one again is not
    assert run_import(cfg, personas, capsys, monkeypatch, S1)[1] == "TOKENS IMPORT: added=0 duplicate=1 refused=0\n"
    assert stored(cfg) == [partial, S1]
    # 1 session record with the largest value of each field: never 40 + 100 output, never the partial 40
    assert table(wb(cfg, personas, capsys, "--by", "batch")[1], "batch") == \
        ["alpha\t0\t1\t0\t1,000\t100\t10,000\t500\t5.00"]


def test_a_record_that_gets_its_price_later_counts(tmp_path, capsys, monkeypatch):
    """Rework 2: a message pushed before its model had a price is no data; the same numbers with usd are added."""
    cfg, personas = make_cfg(tmp_path)
    cfg["tokens"]["sessions_file"] = str(tmp_path / "sessions.jsonl")
    unpriced = {k: v for k, v in S1.items() if k != "usd"}
    assert run_import(cfg, personas, capsys, monkeypatch, unpriced)[1] == "TOKENS IMPORT: added=1 duplicate=0 refused=0\n"
    assert table(wb(cfg, personas, capsys, "--by", "batch")[1], "batch") == ["alpha\t0\t1\t1\t0\t0\t0\t0\t0.00"]
    assert run_import(cfg, personas, capsys, monkeypatch, S1, unpriced)[1] == \
        "TOKENS IMPORT: added=1 duplicate=1 refused=0\n"
    assert run_import(cfg, personas, capsys, monkeypatch, S1)[1] == "TOKENS IMPORT: added=0 duplicate=1 refused=0\n"
    assert table(wb(cfg, personas, capsys, "--by", "batch")[1], "batch") == \
        ["alpha\t0\t1\t0\t1,000\t100\t10,000\t500\t5.00"]


@pytest.mark.parametrize("allowed,added,lines", [(None, 2, 2), ("1 line and 7 bytes", 1, 1)])
def test_a_short_write_never_leaves_a_part_line(tmp_path, capsys, monkeypatch, allowed, added, lines):
    """Rework 1: os.write may write part of the bytes; import loops, and counts only the lines written in full."""
    cfg, personas = make_cfg(tmp_path)
    path = tmp_path / "sessions.jsonl"
    cfg["tokens"]["sessions_file"] = str(path)
    real, budget = tokens.os.write, [len(json.dumps(S2_NO_DATA)) + 1 + 7 if allowed else None]

    def short(fd, data):  # at most 7 bytes for each call; with a budget, a full disk after it
        if fd <= 2:
            return real(fd, data)
        if budget[0] is not None:
            if budget[0] <= 0:
                raise OSError(28, "No space left on device")
            data = data[:budget[0]]
        n = real(fd, data[:7])
        budget[0] = None if budget[0] is None else budget[0] - n
        return n

    monkeypatch.setattr(tokens.os, "write", short)
    code, out, err = run_import(cfg, personas, capsys, monkeypatch, S2_NO_DATA, S1)
    assert out == f"TOKENS IMPORT: added={added} duplicate=0 refused=0\n"
    assert (code, err) == ((0, "") if allowed is None else
                           (1, f"wb: tokens import: cannot write {path}: OSError\n"))
    assert stored(cfg) == [S2_NO_DATA, S1][:lines]  # whole lines only: no part of S1 is left
    monkeypatch.setattr(tokens.os, "write", real)
    run_import(cfg, personas, capsys, monkeypatch, S2_NO_DATA, S1)  # the retry
    assert stored(cfg) == [S2_NO_DATA, S1]


# AC 5: batch cost


def test_batch_cost_is_its_runs_and_its_sessions(home, capsys):
    cfg, personas = home
    sessions(cfg, {**S1, "sessionId": "S4", "id": "msg_4", "batch": "beta", "usd": 0.5})
    rows = table(wb(cfg, personas, capsys, "--by", "batch")[1], "batch")
    # beta: the runs of item 12 (3.00 + 4.00, owner.json gone, its purged batch) + its session record 0.50
    assert rows[1] == "beta\t3\t2\t2\t1,700\t170\t17,000\t650\t7.50"


# AC 6: the merge line, in comment.html and by --line


LINE = ("Tokens: input 300, output 30, cache-read 3,000, cache-write 110, usd 3.00, rounds 1, runs 3"
        " (1 with no data)")


@pytest.fixture
def merged(tmp_path, monkeypatch):
    it = Item(tmp_path, monkeypatch)
    runs = state.home(it.cfg) / "7" / "runs"
    for run, (i, o, cr, cw, usd) in (("001-builder", (100, 10, 1000, 50, 1.0)), ("002-reviewer", (200, 20, 2000, 60, 2.0))):
        (runs / run / "counters.json").write_text(json.dumps(
            {"model": "m-a", "start": "2026-11-24T10:00:00Z", "input_tokens": i, "output_tokens": o,
             "cache_read_tokens": cr, "cache_write_tokens": cw, "usd": usd}), encoding="utf-8")
    counters(it.cfg, "7", "003-reviewer", {"model": "m-a"})  # no data
    counters(it.cfg, "8", "001-builder", {"model": "m-a", "start": "2026-11-24T10:00:00Z", "input_tokens": 9,
                                          "output_tokens": 9, "cache_read_tokens": 9, "cache_write_tokens": 9,
                                          "usd": 9.0})  # another item: never counts
    it.set(rounds_used=1)
    return it


def test_the_merge_comment_has_the_token_line(merged):
    assert merged.run() == f"MERGED {MERGE_SHA}"
    comment = (state.item_dir(merged.cfg, "7") / "deliver" / merged.head / "comment.html").read_text()
    assert f"<p>{LINE}</p>\n" in comment


def test_line_prints_the_merge_line_of_1_item(merged, capsys):
    code, out, err = wb(merged.cfg, merged.personas, capsys, "--item", "7", "--line")
    assert (code, out, err) == (0, LINE + "\n", "")
    merged.run()
    comment = (state.item_dir(merged.cfg, "7") / "deliver" / merged.head / "comment.html").read_text()
    assert f"<p>{out.strip()}</p>" in comment
    assert wb(merged.cfg, merged.personas, capsys, "--item", "9", "--line")[0] == 2  # an unknown item


def test_a_bad_text_warns_and_takes_the_default(merged, capsys):
    merged.cfg["tokens"]["merge_line"] = "Tokens: {input} {nope}"
    code, out, err = wb(merged.cfg, merged.personas, capsys, "--item", "7", "--line")
    assert (code, out) == (0, LINE + "\n")
    assert err == "wb: tokens.merge_line needs exactly the placeholders of its default: the default is used\n"
    merged.cfg["tokens"]["merge_line"] = ("{runs} runs, {no_data} no data, {usd} usd, {rounds} rounds: {input}"
                                          " {output} {cache_read} {cache_write}")
    assert wb(merged.cfg, merged.personas, capsys, "--item", "7", "--line")[1] == \
        "3 runs, 1 no data, 3.00 usd, 1 rounds: 300 30 3,000 110\n"


@pytest.mark.parametrize("key,text", [("merge_line", tokens.DEFAULTS["merge_line"].replace("{runs}", "{runs:d}")),
                                      ("merge_line", tokens.DEFAULTS["merge_line"].replace("{usd}", "{usd:.2f}")),
                                      ("weekly_body", tokens.DEFAULTS["weekly_body"].replace("{runs}", "{runs:d}"))])
def test_a_text_that_does_not_format_with_the_real_types_warns(merged, capsys, key, text):
    """Rework 2: runs and usd are str at run time, so {runs:d} and {usd:.2f} raise there: the default."""
    merged.cfg["tokens"][key] = text
    assert tokens.texts(merged.cfg)[key] == tokens.DEFAULTS[key]
    assert capsys.readouterr().err == \
        f"wb: tokens.{key} needs exactly the placeholders of its default: the default is used\n"
    assert wb(merged.cfg, merged.personas, capsys, "--item", "7", "--line")[:2] == (0, LINE + "\n")
    merged.cfg["tokens"][key] = (tokens.DEFAULTS[key].replace("{runs}", "{runs:>3}").replace("{input}", "{input:s}")
                                 .replace("{usd}", "{usd:s}"))  # specs of the real types: input and usd are str
    assert tokens.texts(merged.cfg)[key] == merged.cfg["tokens"][key] and capsys.readouterr().err == ""


@pytest.mark.parametrize("key,value,why", [("weekly_day", "Monday", "tokens.weekly_day must be 1 of"),
                                           ("weekly_time", "7:00", 'tokens.weekly_time must be "HH:MM"'),
                                           ("sessions_file", "", "tokens.sessions_file must be a file path")])
def test_a_bad_setting_is_a_usage_error(home, capsys, key, value, why):
    cfg, personas = home
    cfg["tokens"][key] = value
    code, _, err = wb(cfg, personas, capsys)
    assert code == 2 and err.startswith(f"wb: {why}")


# AC 7: the weekly push


def at(day: int, hour: int, minute: int = 0, month: int = 11) -> dt.datetime:
    """A local time in Central time, in UTC as the command line passes it."""
    return dt.datetime(2026, month, day, hour, minute, tzinfo=CHI).astimezone(dt.timezone.utc)


@pytest.fixture
def weekly(home, monkeypatch):
    cfg, _ = home
    cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
    cfg["notify"] = {**NOTIFY, "command": ["unused"], "page_url": PAGE}
    pushes = []
    monkeypatch.setattr(notify, "send", lambda command, push: pushes.append(push))
    assert notify.run(cfg, at(30, 5)) == (0, 0, 0)  # the first run of notify: a Monday, before the slot
    notify.run(cfg, at(30, 5, 2))
    assert tokens_pushes(pushes) == [] and "tokens_week" not in state.read_json(state.home(cfg) / notify.STATE,
                                                                                 "notify state")
    return cfg, pushes


def tokens_pushes(pushes) -> list[dict]:
    return [p for p in pushes if p["title"].startswith("Workbench tokens")]


def test_1_weekly_push_at_the_time(weekly):
    cfg, pushes = weekly
    notify.run(cfg, at(30, 6, 59))  # Monday, before 07:00
    assert tokens_pushes(pushes) == []
    notify.run(cfg, at(30, 7, 0))
    notify.run(cfg, at(30, 7, 2))
    notify.run(cfg, at(2, 9, month=12))  # Wednesday of the same week
    assert tokens_pushes(pushes) == [{
        "title": "Workbench tokens, week 2026-W48: $7.00",
        "body": "3 runs and 1 session records. Input 700, output 70, cache-read 7,000, cache-write 150. 2 with no data."
                " Top batches: beta $7.00.",
        "priority": "default", "tags": "workbench", "click": PAGE + "tokens.html"}]
    assert state.read_json(state.home(cfg) / notify.STATE, "notify state")["tokens_week"] == "2026-W48"


def test_the_configured_day_and_time_and_no_click(weekly):
    cfg, pushes = weekly
    cfg["tokens"].update(weekly_day="Wed", weekly_time="09:30")
    cfg["notify"]["page_url"] = ""
    notify.run(cfg, at(30, 7))
    notify.run(cfg, at(2, 9, 29, month=12))
    assert tokens_pushes(pushes) == []
    notify.run(cfg, at(2, 9, 30, month=12))
    assert [(p["title"], p["click"]) for p in tokens_pushes(pushes)] == [("Workbench tokens, week 2026-W48: $7.00",
                                                                           None)]


@pytest.mark.parametrize("old", [False, True])
def test_the_first_weekly_run_with_no_stamp_sends_once(home, monkeypatch, old):
    """Rework 1: with no tokens_week (a fresh notify state, or one of a notify before tokens), a run before the slot
    sends and stamps nothing; the first run at or after it sends the last full week, then no repeat."""
    cfg, _ = home
    cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
    cfg["notify"] = {**NOTIFY, "command": ["unused"], "page_url": PAGE}
    pushes = []
    monkeypatch.setattr(notify, "send", lambda command, push: pushes.append(push))
    path = state.home(cfg) / notify.STATE
    if old:  # the state of a notify before tokens, written at its first run on the 29th
        state.write_json(path, {"offset": 0, "sent": {}, "held": [], "fyi": [], "fyi_last": None, "merged": 0,
                                "digest_last": at(29, 7).astimezone(CHI).isoformat()})
    else:
        assert notify.run(cfg, at(30, 6)) == (0, 0, 0)  # the first run of notify
    notify.run(cfg, at(30, 6, 58))  # Monday before 07:00
    assert tokens_pushes(pushes) == [] and "tokens_week" not in state.read_json(path, "notify state")
    notify.run(cfg, at(30, 7, 0))
    notify.run(cfg, at(30, 7, 2))
    notify.run(cfg, at(3, 9, month=12))
    assert [p["title"] for p in tokens_pushes(pushes)] == ["Workbench tokens, week 2026-W48: $7.00"]
    assert state.read_json(path, "notify state")["tokens_week"] == "2026-W48"


def test_a_notify_with_no_state_after_the_slot_sends_the_week_once(home, monkeypatch):
    """Rework 2: notify starts with no state file on a Thursday, after the slot of the 30th; with no stamp, its next
    run sends the last full week, then stamps it, and a later run of the week sends none."""
    cfg, _ = home
    cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
    cfg["notify"] = {**NOTIFY, "command": ["unused"], "page_url": PAGE}
    pushes = []
    monkeypatch.setattr(notify, "send", lambda command, push: pushes.append(push))
    assert notify.run(cfg, at(3, 9, month=12)) == (0, 0, 0)  # the first run of notify writes its state
    notify.run(cfg, at(3, 9, 2, month=12))
    notify.run(cfg, at(4, 9, month=12))
    assert [p["title"] for p in tokens_pushes(pushes)] == ["Workbench tokens, week 2026-W48: $7.00"]
    assert state.read_json(state.home(cfg) / notify.STATE, "notify state")["tokens_week"] == "2026-W48"


def test_top_batches_go_by_usd(weekly):
    """Rework 1 (a reviewer Low): the batch with the most usd comes first, not the first name."""
    cfg, pushes = weekly
    sessions(cfg, {**S1, "sessionId": "S9", "id": "msg_9", "timestamp": "2026-11-26T08:00:00Z", "batch": "zeta",
                   "usd": 9.0})
    notify.run(cfg, at(30, 7))
    assert tokens_pushes(pushes)[0]["body"].endswith("Top batches: zeta $9.00, beta $7.00.")


def test_no_weekly_push_in_the_quiet_hours(weekly):
    cfg, pushes = weekly
    cfg["tokens"]["weekly_time"] = "05:00"
    notify.run(cfg, at(30, 5))  # quiet until 06:30: the push waits, the week is not marked
    assert tokens_pushes(pushes) == []
    notify.run(cfg, at(30, 6, 30))
    assert len(tokens_pushes(pushes)) == 1


# AC 8: the page


def test_the_tokens_page(home, tmp_path, monkeypatch):
    cfg, personas = home
    monkeypatch.setattr(pages, "_utc", lambda: "2026-11-30T12:00:00Z")
    out = tmp_path / "pages"
    assert main(["pages", "--out", str(out)], cfg=cfg, personas=personas) == 0
    text = (out / "tokens.html").read_text(encoding="utf-8")
    blocks = re.findall(r"<details( open)?>\n<summary>(.*?)</summary>\n(.*?)</details>", text, re.S)
    assert [(o, s) for o, s, _ in blocks] == [(" open", "7 days"), ("", "30 days"), ("", "12 weeks")]
    for (_, _, body), last in zip(blocks, ("day", "day", "week")):
        assert re.findall(r"<h3>(.*?)</h3>", body) == [f"By {g}" for g in ("batch", "item", "role", "model", last)]
    week7 = blocks[0][2].split("<h3>By item</h3>")[0]
    # the 7 days to the 30th: from the 24th, item 12 and session S2
    assert "<tr><td>beta</td><td>3</td><td>1</td><td>2</td><td>700</td><td>70</td><td>7,000</td><td>150</td>" \
           "<td>7.00</td></tr>" in week7 and "alpha" not in week7
    assert "<td>alpha</td><td>2</td><td>1</td>" in blocks[1][2]
    assert "<script" not in text and "<form" not in text and 'href="#' not in text
    for f in out.glob("*.html"):
        assert '<nav><a href="index.html">State</a> <a href="results.html">Results</a> <a href="tokens.html">Tokens' \
               '</a></nav>' in f.read_text(encoding="utf-8"), f.name


def test_the_12_weeks_start_on_the_monday_11_weeks_back(home, tmp_path, monkeypatch):
    """Rework 1 (a reviewer Low): on Monday the 30th the 12 weeks are 2026-W38 (from the 14th of September) to W49."""
    cfg, personas = home
    sessions(cfg, *({**S1, "sessionId": f"S{d}", "timestamp": f"2026-09-{d}T12:00:00Z"} for d in (13, 14)))
    monkeypatch.setattr(pages, "_utc", lambda: "2026-11-30T12:00:00Z")
    out = tmp_path / "pages"
    assert main(["pages", "--out", str(out)], cfg=cfg, personas=personas) == 0
    weeks = (out / "tokens.html").read_text(encoding="utf-8").split("<summary>12 weeks</summary>")[1]
    weeks = weeks.split("<h3>By week</h3>")[1]
    assert re.findall(r"<tr><td>(2026-W\d\d)</td>", weeks) == ["2026-W38", "2026-W47", "2026-W48"]


def test_the_example_config_states_the_code_defaults():
    text = (ROOT / "config" / "workbench.example.toml").read_text(encoding="utf-8")
    block = text.split("# [tokens]\n")[1].split("\n\n")[0]
    stated = tomllib.loads("\n".join(x[2:] for x in block.splitlines() if re.match(r"# [a-z_]+ = ", x)))
    assert stated == tokens.DEFAULTS


def test_a_bad_weekly_setting_stops_notify_before_any_send(weekly):
    cfg, pushes = weekly
    events.append(cfg, "stop", "7")
    cfg["tokens"]["weekly_day"] = "Funday"
    with pytest.raises(tokens.UsageError):
        notify.run(cfg, at(30, 9))
    assert pushes == []


# thousands separators on pages, texts and command output


def test_the_tokens_page_counts_have_separators(tmp_path, monkeypatch):
    """AC 1: tokens.html shows 123,456,789, 999, 0 and 1,000+ run/session/no-data counts with separators."""
    cfg, personas = make_cfg(tmp_path)
    counters(cfg, "11", "001-builder", {"model": "m-a", "start": "2026-11-29T10:00:00Z", "input_tokens": 999,
                                        "output_tokens": 0, "cache_read_tokens": 123456789, "cache_write_tokens": 1000,
                                        "usd": 1234.56})
    sessions(cfg, *({**S2_NO_DATA, "sessionId": f"SN{n}", "timestamp": "2026-11-29T08:00:00Z", "batch": "bulk"}
                    for n in range(1000)))
    monkeypatch.setattr(pages, "_utc", lambda: "2026-11-30T12:00:00Z")
    out = tmp_path / "pages"
    assert main(["pages", "--out", str(out)], cfg=cfg, personas=personas) == 0
    html = (out / "tokens.html").read_text(encoding="utf-8")
    assert ("<tr><td>11</td><td>1</td><td>0</td><td>0</td><td>999</td><td>0</td>"
            "<td>123,456,789</td><td>1,000</td><td>1234.56</td></tr>") in html
    assert ("<tr><td>bulk</td><td>0</td><td>1,000</td><td>1,000</td><td>0</td><td>0</td>"
            "<td>0</td><td>0</td><td>0.00</td></tr>") in html
    # 1,000+ runs count too (via totals, which feeds every table and page cell)
    many = [tokens._entry("11", "-", "builder", "m-a", dt.date(2026, 11, 29), "run", [1, 0, 0, 0], 0.01)
            for _ in range(1000)]
    assert tokens.totals(many)["runs"] == "1,000"


def test_merge_line_and_weekly_body_have_separators(tmp_path, monkeypatch, capsys):
    """AC 2: merge_line and weekly_body format token and item counts with separators; rounds, usd, week, top stay."""
    cfg, personas = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = "America/North_Dakota/Center"
    cfg["notify"] = {**NOTIFY, "command": ["unused"], "page_url": PAGE}
    for key in ("weekly_day", "weekly_time"):
        cfg["tokens"].pop(key, None)
    st = state.new("7")
    st["rounds_used"] = 1000
    state.save(cfg, st)
    counters(cfg, "7", "001-builder", {"model": "m-a", "start": "2026-11-25T10:00:00Z", "input_tokens": 1234567,
                                       "output_tokens": 89012, "cache_read_tokens": 12345678,
                                       "cache_write_tokens": 345678, "usd": 1234.50})
    sessions(cfg, *({**S2_NO_DATA, "sessionId": f"SN{n}", "timestamp": "2026-11-25T08:00:00Z", "batch": "alpha"}
                    for n in range(1000)))
    assert tokens.merge_line(cfg, st) == (
        "Tokens: input 1,234,567, output 89,012, cache-read 12,345,678, cache-write 345,678,"
        " usd 1234.50, rounds 1000, runs 1 (0 with no data)")
    pushes = []
    monkeypatch.setattr(notify, "send", lambda command, push: pushes.append(push))
    assert notify.run(cfg, at(30, 5)) == (0, 0, 0)
    notify.run(cfg, at(30, 7, 0))
    (wp,) = tokens_pushes(pushes)
    assert wp["title"] == "Workbench tokens, week 2026-W48: $1234.50"
    assert wp["body"] == (
        "1 runs and 1,000 session records. Input 1,234,567, output 89,012, cache-read 12,345,678,"
        " cache-write 345,678. 1,000 with no data. Top batches: - $1234.50, alpha $0.00.")


@pytest.mark.parametrize("key,field", [("merge_line", "runs"), ("merge_line", "no_data"),
                                       ("weekly_body", "runs"), ("weekly_body", "sessions"),
                                       ("weekly_body", "no_data")])
def test_runs_d_format_spec_warns_and_uses_default(tmp_path, capsys, key, field):
    """AC 2: counts are now strings, so {runs:d} etc. warn and fall back to the default, while {runs:s} is accepted."""
    cfg, _ = make_cfg(tmp_path)
    cfg["tokens"][key] = tokens.DEFAULTS[key].replace(f"{{{field}}}", f"{{{field}:d}}")
    assert tokens.texts(cfg)[key] == tokens.DEFAULTS[key]
    assert capsys.readouterr().err == \
        f"wb: tokens.{key} needs exactly the placeholders of its default: the default is used\n"
    cfg["tokens"][key] = tokens.DEFAULTS[key].replace(f"{{{field}}}", f"{{{field}:s}}")
    assert tokens.texts(cfg)[key] == cfg["tokens"][key] and capsys.readouterr().err == ""


def test_tokens_table_counts_have_separators(tmp_path, capsys):
    """AC 3: wb tokens tables separate counts and token sums, not usd."""
    cfg, personas = make_cfg(tmp_path)
    counters(cfg, "11", "001-builder", {"model": "m-a", "start": "2026-11-29T10:00:00Z", "input_tokens": 1234567,
                                        "output_tokens": 2345, "cache_read_tokens": 9876543,
                                        "cache_write_tokens": 4567, "usd": 1234.50})
    code, out, err = wb(cfg, personas, capsys, "--by", "item")
    assert code == 0 and err == ""
    assert table(out, "item") == ["11\t1\t0\t0\t1,234,567\t2,345\t9,876,543\t4,567\t1234.50"]


def test_import_counts_have_separators(tmp_path, capsys, monkeypatch):
    """AC 3: TOKENS IMPORT formats added=, duplicate= and refused= with thousands separators."""
    cfg, personas = make_cfg(tmp_path)
    cfg["tokens"]["sessions_file"] = str(tmp_path / "sessions.jsonl")
    good = [{**S2_NO_DATA, "sessionId": f"SG{n}"} for n in range(1000)]
    dups = [{**S2_NO_DATA, "sessionId": f"SG{n}"} for n in range(1000)]
    bad = ["not json\n"] * 1000
    code, out, _ = run_import(cfg, personas, capsys, monkeypatch, *good, *dups, *bad)
    assert code == 1 and out == "TOKENS IMPORT: added=1,000 duplicate=1,000 refused=1,000\n"
