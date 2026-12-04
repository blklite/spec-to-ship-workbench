"""`wb pages`, a usage grid card for each subscription on index.html."""

from __future__ import annotations

import datetime as dt
import html
import json
import re
import subprocess
from zoneinfo import ZoneInfo

import pytest

from conftest import ROOT
from wb import pages, state, status, usage
from wb.cli import main
from wb_fakes import make_cfg

TZ_NAME = "America/North_Dakota/Center"
TZ = ZoneInfo(TZ_NAME)
BUILT = "2026-11-26T18:00:00Z"  # Nov 26, 12:00 PM CST
NOW = dt.datetime(2026, 11, 26, 18, 0, 0, tzinfo=dt.timezone.utc)


def run_pages(cfg, personas, out):
    return main(["pages", "--out", str(out)], cfg=cfg, personas=personas)


def usage_card_html(out) -> str:
    text = (out / "index.html").read_text(encoding="utf-8")
    cards = dict(re.findall(r'<section class="card">\n<h2>(.*?)</h2>\n(.*?)</section>\n', text, re.S))
    assert "Usage" in cards
    return cards["Usage"]


def table_parts(fragment: str) -> tuple[list[str], list[list[str]]]:
    """(header texts, rows of raw cell HTML) from the first table in fragment."""
    head = [html.unescape(h) for h in re.findall(r"<th>(.*?)</th>", fragment)]
    body_rows = [re.findall(r"<td>(.*?)</td>", r) for r in re.findall(r"<tr>(<td>.*?)</tr>", fragment)]
    return head, body_rows


def cell_text(cell_html: str) -> str:
    """Visible plain text of a table cell."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", cell_html)).split())


def sample(time, group, credential, window, used, resets_at, source="fake", error=None):
    return {"time": time, "group": group, "credential": credential, "window": window,
            "used_percent": used, "resets_at": resets_at, "source": source, "error": error}


def add_step_item(cfg, tmp_path, item_id, step_specs):
    """Create an item with finished steps: step_specs is [(runner, role, end_iso), ...]."""
    st = state.new(item_id)
    steps = []
    for n, (runner, role, end_iso) in enumerate(step_specs, start=1):
        run = tmp_path / "runs" / item_id / str(n)
        run.mkdir(parents=True, exist_ok=True)
        if end_iso is not None:
            (run / "counters.json").write_text(json.dumps({"end": end_iso}), encoding="utf-8")
        steps.append({"n": n, "stage": "build", "role": role, "runner": runner, "run_folder": str(run),
                      "status": "OK", "last_line": "OK", "reason": None, "usd": 0.1, "seconds": 1.0,
                      "tokens": dict.fromkeys(status.TOKENS, 1), "head_before": None, "head_after": None,
                      "outcome": None})
    st["steps"] = steps
    state.save(cfg, st)


# AC 1: the grid

def test_the_grid_matches_wb_status(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "_utc", lambda: BUILT)
    cfg, personas = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = TZ_NAME
    cfg["runners"]["r-claude"] = {"adapter": "claude", "model": "m"}
    cfg["runners"]["r-codex"] = {"adapter": "codex", "model": "m"}
    cfg["runners"]["r-agy"] = {"adapter": "antigravity", "model": "m"}

    # Items with steps on today (Nov 26 CST), 6 days ago (Nov 20 CST), and 7 days ago (Nov 19 CST, outside 7 days).
    # Nov 26 01:00 CST = Nov 26 07:00 UTC. The local date of a build after midnight UTC is tested in
    # test_steps_today_use_the_local_date.
    add_step_item(cfg, tmp_path, "1", [
        ("r-claude", "builder", "2026-11-26T07:00:00Z"),   # Nov 26 CST (today)
        ("r-claude", "reviewer", "2026-11-20T18:00:00Z"),  # Nov 20 CST (today - 6 days: in 7 days)
        ("r-claude", "builder", "2026-11-19T18:00:00Z"),   # Nov 19 CST (today - 7 days: outside 7 days)
        ("r-codex", "second-reviewer", "2026-11-26T15:00:00Z"),  # Nov 26 CST (today)
        ("r-codex", "second-reviewer", "2026-11-25T15:00:00Z"),  # Nov 25 CST (in 7 days)
        ("r-agy", "builder", "2026-11-21T05:30:00Z"),      # Nov 20 23:30 CST (in 7 days, not today)
    ])

    # Fixture samples across all 3 groups:
    # - claude: review-token listed before claude-token in the file, to prove CLAUDE_CREDENTIALS order;
    #   older sample superseded by newer; extra window seven_day_opus has no column but is the newest
    #   sample of claude-token, so it gives Last sample;
    #   claude-token 5h window past its reset -> not reported.
    # - codex: older 5h hit (100.0%) 2 days ago + current 5h (33.0%) and weekly (62.5%).
    # - antigravity: 2 model groups ("Gemini Models", "Claude and GPT models") + extra group outside GROUPS ignored.
    samples = [
        # review-token is the first claude credential in the file; the grid still lists claude-token first
        sample("2026-11-26T16:00:00Z", "claude", "review-token", "5h", 12.0, "2026-11-26T21:00:00Z"),
        sample("2026-11-26T16:00:00Z", "claude", "review-token", "weekly", 48.0, "2026-11-30T01:00:00Z"),
        # Older claude samples (should be superseded)
        sample("2026-11-25T10:00:00Z", "claude", "claude-token", "weekly", 10.0, "2026-11-29T01:00:00Z"),
        # Historical 5h hit for claude (within 7 days) and one 8 days ago (outside 7 days)
        sample("2026-11-24T12:00:00Z", "claude", "claude-token", "5h", 100.0, "2026-11-24T17:00:00Z"),
        sample("2026-11-18T12:00:00Z", "claude", "claude-token", "5h", 100.0, "2026-11-18T17:00:00Z"),
        # claude-token: 5h reset at 2026-11-26T18:00:00Z == NOW (passed -> not reported); weekly current; extra window
        sample("2026-11-26T17:30:00Z", "claude", "claude-token", "5h", 80.0, "2026-11-26T18:00:00Z"),
        sample("2026-11-26T17:45:00Z", "claude", "claude-token", "weekly", 6.0, "2026-11-29T01:00:00Z"),
        sample("2026-11-26T17:50:00Z", "claude", "claude-token", "seven_day_opus", 95.0, "2026-11-29T01:00:00Z"),
        # codex: 2 distinct 5h hits in last 7 days + current samples
        sample("2026-11-24T10:00:00Z", "codex", "codex", "5h", 100.0, "2026-11-24T15:00:00Z"),
        sample("2026-11-25T10:00:00Z", "codex", "codex", "5h", 100.0, "2026-11-25T15:00:00Z"),
        sample("2026-11-26T17:00:00Z", "codex", "codex", "5h", 33.0, "2026-11-26T22:00:00Z"),
        sample("2026-11-26T17:00:00Z", "codex", "codex", "weekly", 62.5, "2026-12-01T06:30:00Z"),
        # antigravity: 2 model groups (weekly past reset on second group -> weekly and weekly resets not reported)
        sample("2026-11-26T16:30:00Z", "antigravity", "Gemini Models", "5h", 0.0, "2026-11-26T21:30:00Z"),
        sample("2026-11-26T16:30:00Z", "antigravity", "Gemini Models", "weekly", 88.0, "2026-12-02T05:00:00Z"),
        sample("2026-11-26T16:30:00Z", "antigravity", "Claude and GPT models", "5h", 91.0, "2026-11-26T21:30:00Z"),
        sample("2026-11-26T16:30:00Z", "antigravity", "Claude and GPT models", "weekly", 40.0, "2026-11-26T17:00:00Z"),
        # Group outside usage.GROUPS: must be left out
        sample("2026-11-26T17:00:00Z", "other", "other-cred", "5h", 50.0, "2026-11-26T22:00:00Z"),
    ]
    usage.record(cfg, samples, trigger="status")

    out = tmp_path / "pages"
    assert run_pages(cfg, personas, out) == 0

    # Placement: Usage card is right after Stage and before Waits
    index_text = (out / "index.html").read_text(encoding="utf-8")
    headings = re.findall(r'<section class="card">\n<h2>(.*?)</h2>', index_text)
    assert headings.index("Usage") == headings.index("Stage") + 1
    assert headings.index("Waits") == headings.index("Usage") + 1

    head, body_rows = table_parts(usage_card_html(out))
    assert head == ["Subscription", "5-hour used", "Weekly used", "Weekly resets",
                    "Quota hits (7 days)", "Steps (today / 7 days)", "Last sample"]

    # Compare every row with wb status's own functions on the newest good samples (Ruling 1)
    newest_current = [
        usage._current(s, NOW) for s in (
            samples[5], samples[6], samples[0], samples[1],
            samples[10], samples[11], samples[12], samples[13], samples[14], samples[15],
        )
    ]
    status_quota = [line for g in usage.GROUPS for line in usage.quota_lines(newest_current, g, TZ)]
    hit_map = usage.hits(samples, NOW)
    step_map = usage.counts(cfg, status.items(cfg), TZ)
    today = NOW.astimezone(TZ).date()

    assert len(body_rows) == len(status_quota) == 5
    for row_cells, qline in zip(body_rows, status_quota):
        sub, h5, wk, reset, hits_7, steps_txt, last_txt = [cell_text(c) for c in row_cells]
        group = sub.split(" ", 1)[0]
        # Quota line format: "  <group> <cred>: 5h <...>; weekly <...>"
        prefix, rest = qline.strip().split(": ", 1)
        part_5h, part_wk = rest.split("; ", 1)
        assert sub == prefix
        if part_5h == "5h not reported":
            assert h5 == "not reported"
        else:
            assert h5 == part_5h.split(" ")[1]
        if part_wk == "weekly not reported":
            assert wk == "not reported"
            assert reset == "not reported"
        else:
            assert wk == part_wk.split(" ")[1]
            expected_reset = part_wk.split(", resets ", 1)[1]
            assert reset == expected_reset
        # Hits line check
        assert f"5h {hits_7} in 7 days" in usage.hits_line(group, hit_map.get(group))
        # Steps (today / 7 days) check from usage.counts
        days = step_map.get(group, {}).get("days", {})
        exp_today = days.get(today, 0)
        exp_week = sum(days.get(today - dt.timedelta(days=n), 0) for n in range(7))
        assert steps_txt == f"{status.num(exp_today)} / {status.num(exp_week)}"

    # Verify exact expected row values (catches swapped 5h/weekly, wrong steps, wrong hits, wrong last sample)
    visible = [[cell_text(c) for c in r] for r in body_rows]
    assert visible == [
        ["claude claude-token", "not reported", "6.0%", "Nov 28, 7:00 PM CST", "1", "1 / 2", "Nov 26, 11:50 AM CST"],
        ["claude review-token", "12.0%", "48.0%", "Nov 29, 7:00 PM CST", "1", "1 / 2", "Nov 26, 10:00 AM CST"],
        ["codex codex", "33.0%", "62.5%", "Dec 1, 12:30 AM CST", "2", "1 / 2", "Nov 26, 11:00 AM CST"],
        ["antigravity Gemini Models", "0.0%", "88.0%", "Dec 1, 11:00 PM CST", "0", "0 / 1", "Nov 26, 10:30 AM CST"],
        ["antigravity Claude and GPT models", "91.0%", "not reported", "not reported", "0", "0 / 1",
         "Nov 26, 10:30 AM CST"],
    ]
    # Group outside GROUPS must not appear
    assert "other-cred" not in usage_card_html(out)
    # seven_day_opus has no column: its 95.0% is never shown (it gives only Last sample)
    assert "95.0%" not in usage_card_html(out)


def test_last_sample_is_newest_across_all_windows(tmp_path, monkeypatch):
    """Last sample is the newest time across every window of the row, not only 5h and weekly."""
    monkeypatch.setattr(pages, "_utc", lambda: BUILT)
    cfg, personas = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = TZ_NAME
    usage.record(cfg, [
        sample("2026-11-26T17:00:00Z", "claude", "claude-token", "weekly", 20.0, "2026-11-29T01:00:00Z"),
        sample("2026-11-26T17:50:00Z", "claude", "claude-token", "seven_day_opus", 95.0, "2026-11-29T01:00:00Z"),
    ])
    out = tmp_path / "pages"
    assert run_pages(cfg, personas, out) == 0
    _, body_rows = table_parts(usage_card_html(out))
    visible = [[cell_text(c) for c in r] for r in body_rows]
    assert visible == [
        ["claude claude-token", "not reported", "20.0%", "Nov 28, 7:00 PM CST", "0", "0 / 0", "Nov 26, 11:50 AM CST"],
    ]


def test_steps_today_use_the_local_date(tmp_path, monkeypatch):
    """A build after midnight UTC but before midnight in pages.time_zone counts today on the local date."""
    built = "2026-11-27T03:00:00Z"  # Nov 26, 9:00 PM CST: the UTC date is already Nov 27
    monkeypatch.setattr(pages, "_utc", lambda: built)
    cfg, personas = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = TZ_NAME
    cfg["runners"]["r-codex"] = {"adapter": "codex", "model": "m"}
    add_step_item(cfg, tmp_path, "1", [
        ("r-codex", "builder", "2026-11-27T02:00:00Z"),  # Nov 26 8:00 PM CST: today, local date
        ("r-codex", "reviewer", "2026-11-26T05:00:00Z"),  # Nov 25 11:00 PM CST: in 7 days, not today
    ])
    usage.record(cfg, [
        sample("2026-11-27T02:30:00Z", "codex", "codex", "weekly", 10.0, "2026-12-01T06:30:00Z"),
    ])
    out = tmp_path / "pages"
    assert run_pages(cfg, personas, out) == 0
    _, body_rows = table_parts(usage_card_html(out))
    assert [cell_text(c) for c in body_rows[0]][5] == "1 / 2"


def test_only_sampled_credentials_and_non_standard_window(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "_utc", lambda: BUILT)
    cfg, personas = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = TZ_NAME
    usage.record(cfg, [
        sample("2026-11-26T17:00:00Z", "claude", "claude-token", "weekly", 20.0, "2026-11-29T01:00:00Z"),
        sample("2026-11-26T17:15:00Z", "antigravity", "Gemini 4 Argon", "daily", 15.0, "2026-11-27T01:00:00Z"),
    ])
    out = tmp_path / "pages"
    assert run_pages(cfg, personas, out) == 0
    _, body_rows = table_parts(usage_card_html(out))
    visible = [[cell_text(c) for c in r] for r in body_rows]
    assert visible == [
        ["claude claude-token", "not reported", "20.0%", "Nov 28, 7:00 PM CST", "0", "0 / 0", "Nov 26, 11:00 AM CST"],
        ["antigravity Gemini 4 Argon", "not reported", "not reported", "not reported", "0", "0 / 0",
         "Nov 26, 11:15 AM CST"],
    ]
    assert "review-token" not in usage_card_html(out)


# AC 2: bars

@pytest.mark.parametrize("pct,cls", [
    (-5.0, "bar-0"),
    (0.0, "bar-0"),
    (49.9, "bar-0"),
    (50.0, "bar-50"),
    (74.9, "bar-50"),
    (75.0, "bar-75"),
    (89.9, "bar-75"),
    (90.0, "bar-90"),
    (99.9, "bar-90"),
    (100.0, "bar-100"),
    (120.0, "bar-100"),
])
def test_bar_class_at_each_edge(pct, cls):
    assert pages.usage_bar_class(pct) == cls


def test_bar_markup_and_css_use_classes_with_no_inline_style(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "_utc", lambda: BUILT)
    cfg, personas = make_cfg(tmp_path)
    usage.record(cfg, [
        sample("2026-11-26T17:00:00Z", "claude", "claude-token", "5h", 49.9, "2026-11-26T22:00:00Z"),
        sample("2026-11-26T17:00:00Z", "claude", "claude-token", "weekly", 50.0, "2026-11-29T01:00:00Z"),
        sample("2026-11-26T17:00:00Z", "codex", "codex", "5h", 75.0, "2026-11-26T22:00:00Z"),
        sample("2026-11-26T17:00:00Z", "codex", "codex", "weekly", 90.0, "2026-11-29T01:00:00Z"),
        sample("2026-11-26T17:00:00Z", "antigravity", "Gemini Models", "5h", 100.0, "2026-11-26T22:00:00Z"),
    ])
    out = tmp_path / "pages"
    assert run_pages(cfg, personas, out) == 0
    card_html = usage_card_html(out)
    assert "style=" not in card_html.lower()
    _, body_rows = table_parts(card_html)
    # claude-token: 5h 49.9% (bar-0), weekly 50.0% (bar-50)
    assert '49.9% <span class="bar" aria-hidden="true"><span class="bar-0"></span></span>' == body_rows[0][1]
    assert '50.0% <span class="bar" aria-hidden="true"><span class="bar-50"></span></span>' == body_rows[0][2]
    # codex: 5h 75.0% (bar-75), weekly 90.0% (bar-90)
    assert '75.0% <span class="bar" aria-hidden="true"><span class="bar-75"></span></span>' == body_rows[1][1]
    assert '90.0% <span class="bar" aria-hidden="true"><span class="bar-90"></span></span>' == body_rows[1][2]
    # antigravity: 5h 100.0% (bar-100), weekly not reported (no bar)
    assert '100.0% <span class="bar" aria-hidden="true"><span class="bar-100"></span></span>' == body_rows[2][1]
    assert body_rows[2][2] == "not reported"
    # CSS defines percent widths for all 5 classes
    for cls in ("bar-0", "bar-50", "bar-75", "bar-90", "bar-100"):
        assert re.search(rf"\.{cls} \{{[^}}]*width:\s*\d+%;", pages.STYLE), cls


# AC 3: no probe

def test_pages_never_probe(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "_utc", lambda: BUILT)
    cfg, personas = make_cfg(tmp_path)
    usage.record(cfg, [
        sample("2026-11-26T17:00:00Z", "codex", "codex", "5h", 25.0, "2026-11-26T22:00:00Z"),
    ])

    def boom(*args, **kwargs):
        raise AssertionError(f"wb pages must not probe or run a CLI: {args!r}")

    monkeypatch.setattr(usage, "snapshot", boom)
    monkeypatch.setattr(usage, "_codex_probe", boom)
    monkeypatch.setattr(usage, "sample", boom)
    monkeypatch.setattr(usage, "record", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)

    out = tmp_path / "pages"
    assert run_pages(cfg, personas, out) == 0
    card_html = usage_card_html(out)
    assert "codex codex" in card_html and "25.0%" in card_html


# AC 4: empty and bad data, escaping, and error-only groups

def test_no_sample_file(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "_utc", lambda: BUILT)
    cfg, personas = make_cfg(tmp_path)
    state.home(cfg).mkdir(parents=True)
    out = tmp_path / "pages"
    assert run_pages(cfg, personas, out) == 0
    assert usage_card_html(out) == "<p>No usage samples yet.</p>\n"


def test_empty_file(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "_utc", lambda: BUILT)
    cfg, personas = make_cfg(tmp_path)
    p = usage.path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("", encoding="utf-8")
    out = tmp_path / "pages"
    assert run_pages(cfg, personas, out) == 0
    assert usage_card_html(out) == "<p>No usage samples yet.</p>\n"


def test_unreadable_sample_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(pages, "_utc", lambda: BUILT)
    cfg, personas = make_cfg(tmp_path)
    usage.path(cfg).mkdir(parents=True, exist_ok=True)  # directory -> OSError on read_bytes
    out = tmp_path / "pages"
    assert run_pages(cfg, personas, out) == 0
    assert "the usage samples were not read" in capsys.readouterr().err
    assert usage_card_html(out) == "<p>No usage samples yet.</p>\n"


def test_bad_lines_are_left_out(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "_utc", lambda: BUILT)
    cfg, personas = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = TZ_NAME
    bad_lines = [
        "not json",
        "[1, 2, 3]",
        json.dumps({"group": "codex", "time": "2026-11-26T17:00:00Z"}),  # missing keys
        json.dumps(sample("not-a-time", "codex", "codex", "5h", 10.0, None)),
        json.dumps(sample("2026-11-26T17:00:00Z", "codex", 123, "5h", 10.0, None)),
        json.dumps(sample("2026-11-26T17:00:00Z", "codex", ["list"], "5h", 100.0, None)),
        json.dumps(sample("2026-11-26T17:00:00Z", "codex", "codex", None, 10.0, None)),
        json.dumps(sample("2026-11-26T17:00:00Z", "codex", "codex", "5h", "fifty", None)),
        json.dumps(sample("2026-11-26T17:00:00Z", "codex", "codex", "5h", True, None)),
        '{"time":"2026-11-26T17:00:00Z","group":"codex","credential":"codex","window":"5h","used_percent":NaN,"resets_at":null,"error":null}',
        json.dumps(sample("2026-11-26T17:00:00Z", "codex", "codex", "5h", 10**400, None)),
        json.dumps(sample("2026-11-26T17:00:00Z", "codex", "codex", "5h", 10.0, ["bad"])),
        json.dumps(sample("2026-11-26T17:00:00Z", "codex", "codex", "5h", 10.0, None, error=99)),
    ]
    p = usage.path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    # First: only bad lines -> No usage samples yet.
    p.write_text("\n".join(bad_lines) + "\n", encoding="utf-8")
    out = tmp_path / "pages-only-bad"
    assert run_pages(cfg, personas, out) == 0
    assert usage_card_html(out) == "<p>No usage samples yet.</p>\n"

    # Second: bad lines mixed with 1 good line -> only the good row renders
    good_line = json.dumps(sample("2026-11-26T17:00:00Z", "codex", "codex", "5h", 22.0, "2026-11-26T22:00:00Z"))
    p.write_text("\n".join([*bad_lines, good_line]) + "\n", encoding="utf-8")
    out2 = tmp_path / "pages-mixed"
    assert run_pages(cfg, personas, out2) == 0
    _, body_rows = table_parts(usage_card_html(out2))
    assert [[cell_text(c) for c in r] for r in body_rows] == [
        ["codex codex", "22.0%", "not reported", "not reported", "0", "0 / 0", "Nov 26, 11:00 AM CST"],
    ]


def test_credential_is_escaped(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "_utc", lambda: BUILT)
    cfg, personas = make_cfg(tmp_path)
    usage.record(cfg, [
        sample("2026-11-26T17:00:00Z", "codex", 'a<b"c&d', "5h", 10.0, "2026-11-26T22:00:00Z"),
        sample("2026-11-26T17:00:00Z", "antigravity", None, None, None, None, error="<script>x</script>"),
    ])
    out = tmp_path / "pages"
    assert run_pages(cfg, personas, out) == 0
    text = (out / "index.html").read_text(encoding="utf-8")
    card_html = usage_card_html(out)
    assert "a<b" not in text and "<script>x</script>" not in text
    assert "codex a&lt;b&quot;c&amp;d" in card_html
    assert "antigravity: unavailable: &lt;script&gt;x&lt;/script&gt;" in card_html


def test_error_only_group_and_good_beats_newer_error(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "_utc", lambda: BUILT)
    cfg, personas = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = TZ_NAME
    cfg["runners"]["r-agy"] = {"adapter": "antigravity", "model": "m"}
    add_step_item(cfg, tmp_path, "2", [("r-agy", "builder", "2026-11-26T12:00:00Z")])
    usage.record(cfg, [
        # codex: good sample followed by newer error -> good row stays, Last sample shows old good time
        sample("2026-11-26T15:00:00Z", "codex", "codex", "5h", 30.0, "2026-11-26T22:00:00Z"),
        sample("2026-11-26T17:30:00Z", "codex", None, None, None, None, error="temporary failure"),
        # antigravity: error-only group -> newest error wins, steps still shown
        sample("2026-11-26T15:00:00Z", "antigravity", None, None, None, None, error="older error"),
        sample("2026-11-26T17:15:00Z", "antigravity", None, None, None, None, error="no sign-in home"),
    ])
    out = tmp_path / "pages"
    assert run_pages(cfg, personas, out) == 0
    _, body_rows = table_parts(usage_card_html(out))
    assert [[cell_text(c) for c in r] for r in body_rows] == [
        ["codex codex", "30.0%", "not reported", "not reported", "0", "0 / 0", "Nov 26, 9:00 AM CST"],
        ["antigravity: unavailable: no sign-in home", "not reported", "not reported", "not reported",
         "0", "1 / 1", "Nov 26, 11:15 AM CST"],
    ]


def test_hand_edited_state_without_steps_does_not_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "_utc", lambda: BUILT)
    cfg, personas = make_cfg(tmp_path)
    folder = state.home(cfg) / "hand"
    folder.mkdir(parents=True)
    # Minimal valid state.json with no steps field, plus an item with malformed step tokens
    (folder / "state.json").write_text(json.dumps({"version": state.VERSION, "id": "hand",
                                                   "stage": "build", "status": "running"}), encoding="utf-8")
    usage.record(cfg, [
        sample("2026-11-26T17:00:00Z", "codex", "codex", "5h", 15.0, "2026-11-26T22:00:00Z"),
    ])
    out = tmp_path / "pages"
    assert run_pages(cfg, personas, out) == 0
    assert "codex codex" in usage_card_html(out)


# AC 5: docs

def test_readme_names_the_usage_card():
    text = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    section = text.split("\n## Usage and quota\n", 1)[1].split("\n## ", 1)[0]
    assert "`Usage`" in section
    for col in pages.USAGE_HEAD:
        assert col in section, col





