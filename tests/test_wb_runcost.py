"""wb usage, tokens, cost and time per role from the run folders."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from wb import cli
from wb_fakes import make_cfg

HEADER = "role\truns\tno-data\tinput\toutput\tcache-read\tcache-write\tusd\tseconds\tcontext"
WB = Path(__file__).resolve().parents[1] / "wb"


def counters(i=10, o=1, cr=100, cw=5, usd=0.1, s=60, start="2026-11-20T10:00:00Z", **more) -> dict:
    return {"start": start, "end": start, "seconds": s, "cli_seconds": s, "input_tokens": i, "output_tokens": o,
            "cache_read_tokens": cr, "cache_write_tokens": cw, "usd": usd, "runner": "r", "adapter": "a", **more}


def init(tools=("Read", "Grep"), mcp=("wb",), slash=()) -> dict:
    return {"type": "system", "subtype": "init", "tools": list(tools),
            "mcp_servers": [{"name": n, "status": "connected"} for n in mcp], "slash_commands": list(slash)}


def turn(i, cr, cc) -> dict:
    return {"type": "assistant", "message": {"usage": {"input_tokens": i, "cache_read_input_tokens": cr,
                                                       "cache_creation_input_tokens": cc, "output_tokens": 9}}}


def run(cfg, item, name, counters=None, stdout=None) -> Path:
    """A run folder; counters and stdout: a dict, a list of lines (dict or bytes), or bytes as they are."""
    p = Path(cfg["state"]["home"]) / item / "runs" / name
    p.mkdir(parents=True)
    for file, value in (("counters.json", counters), ("stdout.txt", stdout)):
        if isinstance(value, dict):
            (p / file).write_text(json.dumps(value), encoding="utf-8")
        elif isinstance(value, list):
            (p / file).write_bytes(b"".join((x if isinstance(x, bytes) else json.dumps(x).encode()) + b"\n"
                                            for x in value))
        elif value is not None:
            (p / file).write_bytes(value)
    return p


def usage(cfg, personas, capsys, *argv) -> tuple[int, list[str]]:
    try:
        code = cli.main(["usage", *argv], cfg=cfg, personas=personas)
    except SystemExit as e:
        code = e.code
    return code, capsys.readouterr().out.splitlines()


@pytest.fixture
def setup(tmp_path):
    return make_cfg(tmp_path)


def empty(out) -> bool:
    return out == ["USAGE: 0 runs, 0 with no data", HEADER]


# AC 1 and AC 7: the docs


def test_the_docs_state_wb_usage():
    text = (WB / "README.md").read_text(encoding="utf-8")
    command = "python -m wb usage [--since YYYY-MM-DD] [--item <id>]"
    block = text.split("\n## Commands\n", 1)[1].split("\n## ", 1)[0]
    assert command in cli.__doc__ and f"\n{command}\n" in block
    assert block.count("\n| `usage` | ") == 1
    row = next(line for line in block.splitlines() if line.startswith("| `usage` | "))
    for need in ("`USAGE: <n> runs, <k> with no data`", "`role<TAB>runs<TAB>no-data<TAB>input<TAB>output<TAB>"
                 "cache-read<TAB>cache-write<TAB>usd<TAB>seconds<TAB>context`", "`<role> tools <n>: <names>`",
                 "`<role> mcp <n>: <names>`", "`<role> slash <n>: <names>`", "`<role> init: no data`",
                 "no data, never 0", "`counters.json`", "`stdout.txt`", "writes nothing and takes no lock"):
        assert need in row, need


# AC 2: the scan


def test_usage_scans_runs_of_all_items(setup, capsys):
    cfg, personas = setup
    run(cfg, "t1", "001-builder", counters())
    run(cfg, "t2", "002-builder", counters())
    for skipped in ("usage", "pr-reviews", "pr-x-1", ".tmp"):
        run(cfg, skipped, "001-builder", counters())
    for bad in ("01-x", "1000-x", "001-", "abc-builder"):
        run(cfg, "t1", bad, counters())
    (Path(cfg["state"]["home"]) / "t1" / "runs" / "003-file").write_text("{}", encoding="utf-8")
    code, out = usage(cfg, personas, capsys)
    assert code == 0 and out[:3] == ["USAGE: 2 runs, 0 with no data", HEADER,
                                     "builder\t2\t0\t10/20\t1/2\t100/200\t5/10\t0.20\t120\t-"]


def test_item_filter(setup, capsys):
    cfg, personas = setup
    run(cfg, "t1", "001-builder", counters())
    run(cfg, "t2", "001-reviewer", counters())
    code, out = usage(cfg, personas, capsys, "--item", "t1")
    assert code == 0 and out[0] == "USAGE: 1 runs, 0 with no data" and out[2].startswith("builder\t1\t")
    assert len(out) == 5
    for bad in ("usage", "pr-reviews", "pr-x-1", "a b", "../t1", "-x"):
        assert usage(cfg, personas, capsys, f"--item={bad}")[0] == 2, bad
    (Path(cfg["state"]["home"]) / "t3").mkdir()
    for none in ("t3", "t9"):
        assert usage(cfg, personas, capsys, "--item", none) == (0, ["USAGE: 0 runs, 0 with no data", HEADER])


def test_a_state_home_that_does_not_exist(setup, capsys):
    cfg, personas = setup
    code, out = usage(cfg, personas, capsys)
    assert code == 0 and empty(out) and not Path(cfg["state"]["home"]).exists()


def test_since(setup, capsys):
    cfg, personas = setup
    run(cfg, "t1", "001-builder", counters(start="2026-11-19T23:59:59Z"))
    run(cfg, "t1", "002-builder", counters(start="2026-11-20T00:00:00Z"))
    run(cfg, "t1", "003-builder", counters(start="2026-11-21T10:00:00.25Z"))
    for n, bad in enumerate(("2026-02-30T00:00:00Z", "x", 20261121, "2026-11-21 10:00:00Z", "2026-11-21T10:00:00")):
        run(cfg, "t1", f"01{n}-builder", counters(start=bad))
    run(cfg, "t1", "020-builder")
    code, out = usage(cfg, personas, capsys, "--since", "2026-11-20")
    assert code == 0 and out[0] == "USAGE: 2 runs, 0 with no data"
    assert usage(cfg, personas, capsys)[1][0] == "USAGE: 9 runs, 1 with no data"
    for bad in ("2026-13-01", "2026-1-1", "2026-02-30", "x"):
        assert usage(cfg, personas, capsys, "--since", bad)[0] == 2, bad


# AC 3: table 1


def test_table_1_cells(setup, capsys):
    cfg, personas = setup
    run(cfg, "t1", "001-builder", counters(10, 1, 100, 5, 0.10, 60), [init(), turn(1, 2, 3), turn(10, 20, 30)])
    run(cfg, "t1", "002-builder", counters(30, 3, 300, 7, 0.205, 30.5), [init(), turn(5, 5, 5)])
    run(cfg, "t2", "003-builder", None, [turn(100, 0, 0)])
    run(cfg, "t1", "004-reviewer", counters(7, 2, 0, 0, 1, 9.4))
    code, out = usage(cfg, personas, capsys)
    assert code == 0 and out[:4] == ["USAGE: 4 runs, 1 with no data", HEADER,
                                     "builder\t3\t1\t20/40\t2/4\t200/400\t6/12\t0.31\t91\t60",
                                     "reviewer\t1\t0\t7/7\t2/2\t0/0\t0/0\t1.00\t9\t-"]


def test_even_median_rounds_half_up(setup, capsys):
    cfg, personas = setup
    run(cfg, "t1", "001-builder", counters(1, 1, 1, 1, 0.004, 0.5), [turn(1, 0, 0)])
    run(cfg, "t1", "002-builder", counters(2, 2, 2, 2, 0.001, 0), [turn(2, 0, 0)])
    run(cfg, "t1", "003-reviewer", counters(1, 1, 1, 1, 0.5, 1), [turn(1, 0, 0)])
    run(cfg, "t1", "004-reviewer", counters(3, 4, 1, 1, 0.5, 1), [turn(4, 0, 0)])
    code, out = usage(cfg, personas, capsys)
    assert out[2:4] == ["builder\t2\t0\t2/3\t2/3\t2/3\t2/3\t0.01\t1\t2",
                        "reviewer\t2\t0\t2/4\t3/5\t1/2\t1/2\t1.00\t2\t3"]


def test_column_with_no_data_is_dash(setup, capsys):
    cfg, personas = setup
    run(cfg, "t1", "001-builder", counters(usd="unpriced", s=None))
    run(cfg, "t1", "002-builder", counters(cw=None, s=True))
    run(cfg, "t1", "003-builder", counters(i=float("nan")))
    run(cfg, "t1", "004-builder", {k: v for k, v in counters().items() if k != "output_tokens"})
    code, out = usage(cfg, personas, capsys)
    assert out[:3] == ["USAGE: 4 runs, 4 with no data", HEADER, "builder\t4\t4\t-\t-\t-\t-\t-\t120\t-"]


# AC 4: table 2


def test_table_2_claude(setup, capsys):
    cfg, personas = setup
    run(cfg, "t1", "001-builder", counters(), [init(), turn(1, 1, 1)])
    run(cfg, "t1", "002-reviewer", counters(), [init(("Bash", "Read", "Edit"), ("wb", "ado"), ("/review",))])
    code, out = usage(cfg, personas, capsys)
    assert code == 0 and out[4:] == ["", "builder tools 2: Read, Grep", "builder mcp 1: wb", "builder slash 0: ",
                                     "reviewer tools 3: Bash, Read, Edit", "reviewer mcp 2: wb, ado",
                                     "reviewer slash 1: /review"]


def test_table_2_codex_and_missing_file(setup, capsys):
    cfg, personas = setup
    run(cfg, "t1", "001-reviewer", counters(), [{"type": "thread.started", "thread_id": "x"}])
    run(cfg, "t1", "002-builder", counters())
    run(cfg, "t1", "003-checker", counters(), [{"type": "system", "subtype": "other", "tools": []}])
    run(cfg, "t1", "004-tester", counters(), [init(tools=("Read", 3))])
    run(cfg, "t1", "005-writer", counters(), [{**init(), "mcp_servers": [{"status": "x"}]}])
    run(cfg, "t1", "006-asker", counters(), [{**init(), "type": "user"}])
    code, out = usage(cfg, personas, capsys)
    assert code == 0 and out[8:] == ["", "asker init: no data", "builder init: no data", "checker init: no data",
                                     "reviewer init: no data", "tester init: no data", "writer init: no data"]


def test_latest_run(setup, capsys):
    cfg, personas = setup
    run(cfg, "t1", "001-builder", counters(start="2026-11-20T10:00:00.5Z"), [init(tools=("A",))])
    run(cfg, "t1", "002-builder", counters(start="2026-11-20T10:00:00Z"), [init(tools=("B",))])
    run(cfg, "t1", "003-builder", None, [init(tools=("C",))])
    assert usage(cfg, personas, capsys)[1][3:5] == ["", "builder tools 1: A"]
    run(cfg, "t2", "001-builder", counters(start="2026-11-20T10:00:00.5Z"), [init(tools=("D",))])
    assert usage(cfg, personas, capsys)[1][3:5] == ["", "builder tools 1: D"]
    run(cfg, "t2", "009-reviewer", None, [init(tools=("E",))])
    run(cfg, "t2", "010-reviewer", None, [init(tools=("F",))])
    assert "reviewer tools 1: F" in usage(cfg, personas, capsys)[1]


def test_table_2_uses_the_kept_runs(setup, capsys):
    cfg, personas = setup
    run(cfg, "t1", "001-builder", counters(start="2026-11-21T00:00:00Z"), [init(tools=("A",))])
    run(cfg, "t1", "002-builder", counters(start="2026-11-22T00:00:00Z"), [init(tools=("B",))])
    run(cfg, "t2", "003-builder", counters(start="2026-11-23T00:00:00Z"), [init(tools=("C",))])
    assert usage(cfg, personas, capsys, "--item", "t1")[1][3:5] == ["", "builder tools 1: B"]


# AC 5: bad files


def test_bad_files(setup, capsys):
    cfg, personas = setup
    run(cfg, "t1", "001-builder", b"\xff\xfe{")
    run(cfg, "t1", "002-builder", [[1]])
    run(cfg, "t1", "003-builder", b"{")
    run(cfg, "t1", "004-builder", counters(), [b"\xff\xfe", b"not json", [], turn(7, 0, 0), b"{", [1, 2]])
    run(cfg, "t1", "005-reviewer", counters(), b"\xff\n")
    run(cfg, "t1", "006-tester", counters(), [init(), {"type": "assistant", "message": []},
                                              {"type": "assistant", "message": {"usage": [1]}},
                                              {"type": "assistant", "message": {"usage": {"input_tokens": 1}}}])
    code, out = usage(cfg, personas, capsys)
    assert code == 0 and out[0] == "USAGE: 6 runs, 3 with no data"
    assert out[2].startswith("builder\t4\t3\t10/10\t") and out[2].endswith("\t7")
    assert out[3].endswith("\t-") and out[4].endswith("\t-")
    assert out[6:] == ["builder init: no data", "reviewer init: no data", "tester tools 2: Read, Grep",
                       "tester mcp 1: wb", "tester slash 0: "]


# AC 6: read only


def snapshot(home: Path) -> dict:
    return {str(p): os.stat(p).st_mtime_ns for p in [home, *home.rglob("*")]}


def test_usage_writes_nothing(setup, capsys, monkeypatch):
    cfg, personas = setup
    run(cfg, "t1", "001-builder", counters(), [init(), turn(1, 1, 1)])
    run(cfg, "t2", "001-reviewer", b"{")
    home = Path(cfg["state"]["home"])
    before = snapshot(home)
    for argv in ((), ("--item", "t1"), ("--since", "2026-01-01"), ("--item", "t9")):
        assert usage(cfg, personas, capsys, *argv)[0] == 0
    assert snapshot(home) == before


def test_usage_counts_and_tokens_have_separators(setup, capsys, monkeypatch, tmp_path):
    """USAGE counts, runs, no-data, token median/sum and context have commas; usd and seconds do not."""
    from wb import runcost

    cfg, personas = setup
    run(cfg, "t1", "001-builder", counters(999, 1000, 100000, 2000, 600.25, 1800), [turn(1000, 120000, 2456)])
    run(cfg, "t1", "002-builder", counters(1000, 3000, 200000, 4000, 634.25, 1800), [turn(2000, 120000, 2456)])
    code, out = usage(cfg, personas, capsys)
    assert code == 0 and out[:3] == [
        "USAGE: 2 runs, 0 with no data",
        HEADER,
        "builder\t2\t0\t1,000/1,999\t2,000/4,000\t150,000/300,000\t3,000/6,000\t1234.50\t3600\t123,956",
    ]
    missing = tmp_path / "no-run"
    monkeypatch.setattr(runcost, "_runs", lambda h, i, s: [{"role": "builder", "path": missing, "counters": {},
                                                            "start": None} for _ in range(1000)])
    code, out = usage(cfg, personas, capsys)
    assert code == 0 and out[:3] == [
        "USAGE: 1,000 runs, 1,000 with no data",
        HEADER,
        "builder\t1,000\t1,000\t-\t-\t-\t-\t-\t-\t-",
    ]
