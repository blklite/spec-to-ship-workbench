"""the card Summary of results.html and its list pages summary-<window>.html."""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

import pytest

from conftest import ROOT

from wb import pages, state
from wb.cli import main
from wb_fakes import make_cfg

NOW = "2026-11-29T15:00:00Z"  # 09:00 CST; the last local midnight is 2026-11-29T06:00Z
DAY, MONTH = "2026-11-28T12:00:00Z", "2026-11-10T12:00:00Z"  # in the day window; in the month window only
MARK = "SECRET-MARKER"  # a title or a text: never on the card or a list page


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "_utc", lambda: NOW)
    c, personas = make_cfg(tmp_path)
    return {**c, "pages": {"time_zone": "America/North_Dakota/Center"}, "_personas": personas}


def item(cfg, id_, merge=None, records=(), runs=(), **fields):
    """runs: (role, counters) of each step."""
    st = state.new(id_)
    st.update({"stage": "delivery", "status": "ready", "tier": "Medium", "title": f"{MARK} title", **fields})
    st["records"].update({**({"merge": {"sha": "a", "time": merge, "by": "owner"}} if merge else {}), **dict(records)})
    for n, (role, counters) in enumerate(runs, 1):
        folder = state.home(cfg) / id_ / "runs" / f"{n:03d}"
        folder.mkdir(parents=True)
        (folder / "counters.json").write_text(json.dumps(counters), encoding="utf-8")
        st["steps"].append({"n": n, "role": role, "run_folder": str(folder)})
    state.save(cfg, st)


def events(cfg, *lines):
    """Each line: an event dict (kind, item, time, ...) or a raw line."""
    text = "".join((ln if isinstance(ln, str) else json.dumps(ln)) + "\n" for ln in lines)
    state.home(cfg).mkdir(parents=True, exist_ok=True)
    (state.home(cfg) / "events.jsonl").write_text(text, encoding="utf-8")


def ev(kind, item_, time=DAY, **fields):
    return {"v": 1, "time": time, "kind": kind, "item": item_, **fields}


def build(cfg, tmp_path):
    out = tmp_path / "pages"
    state.home(cfg).mkdir(parents=True, exist_ok=True)
    assert main(["pages", "--out", str(out)], cfg=cfg, personas=cfg["_personas"]) == 0
    return out


def card(out) -> str:
    main_ = (out / "results.html").read_text(encoding="utf-8").split("<main>\n")[1].split("</h1>\n", 1)[1]
    assert main_.startswith('<section class="card">\n<h2>Summary</h2>\n<p>Through Nov 28.</p>\n<h3>Last day</h3>\n')
    assert main_.split("</section>\n", 1)[1].startswith('<section class="card">\n<h2>Key figures</h2>\n')
    return main_.split("</section>")[0]


def sections(out) -> dict:
    """The text of each line of each h3 section of the card."""
    parts = re.findall(r"<h3>(.*?)</h3>\n((?:<p>.*?</p>\n)*)", card(out))
    return {h: [re.sub(r"<[^>]+>", "", p) for p in re.findall(r"<p>(.*?)</p>", body)] for h, body in parts}


def day(out) -> list[str]:
    return sections(out)["Last day"]


def test_summary_is_the_first_card_and_an_empty_section_says_no_activity(cfg, tmp_path):
    item(cfg, "1", merge=MONTH)
    s = sections(build(cfg, tmp_path))
    assert list(s) == ["Last day", "Last week", "Last month", "All time"]
    assert s["Last day"] == s["Last week"] == ["No activity."]
    assert s["Last month"][0] == "Merged 1: workbench 1. Tier: Medium 1."


@pytest.mark.parametrize("time, counted", [
    ("2026-11-28T06:00:00Z", (1, 1, 1)), ("2026-11-29T05:59:59.999999Z", (1, 1, 1)),  # start of day; end - 1 µs
    ("2026-11-29T06:00:00Z", (0, 0, 0)), ("2026-11-28T05:59:59Z", (0, 1, 1)),  # end; start of day - 1 s
    ("2026-11-22T06:00:00Z", (0, 1, 1)), ("2026-11-22T05:59:59Z", (0, 0, 1)),
    ("2026-10-30T06:00:00Z", (0, 0, 1)),  # 30 days of 24 h: local 01:00 CDT, as DST ended on Nov 1
    ("2026-10-30T05:30:00Z", (0, 0, 0))])  # local 00:30 CDT: after the local midnight, before the start
def test_window_edges(cfg, tmp_path, time, counted):
    item(cfg, "1", merge=time)
    s = sections(build(cfg, tmp_path))
    assert tuple(int(s[w][0].startswith("Merged 1")) for w in ("Last day", "Last week", "Last month")) == counted


@pytest.fixture
def full(cfg):
    """Activity of each line kind in the day window, in a home with no gate and no wait_end event."""
    spec = state.home(cfg).parent / "spec.md"
    spec.write_text(f"# {MARK} spec", encoding="utf-8")
    item(cfg, "m1", merge=DAY, tier="Low", work={"repo": "brick-inventory"}, value={"points": 5},
         spec={"path": str(spec), "sha256": None},
         records={"gates": [{"head": "h1", "time": DAY, "host": {"passed": 3, "failed": 2},
                             "review": {"findings": [{"severity": "High", "text": f"{MARK} finding"}]}},
                            {"head": "h1", "time": "2026-11-28T13:00:00Z", "host": {"passed": 5, "failed": 0}}]},
         runs=[("rework", {"end": DAY, "usd": 1.5, "seconds": 3600}),
               ("builder", {"end": DAY, "usd": 2, "seconds": 1800}),
               ("rework", {"end": MONTH, "usd": 10.0})])
    item(cfg, "m2", merge=DAY, work={"repo": "brick-inventory"}, value={"points": 7},
         records={"gates": [{"head": "h2", "time": "2026-11-28T13:00:00Z", "host": {"passed": 5, "failed": 0}}],
                  "defects": [{"source": "s", "note": f"{MARK} note", "time": DAY}]})
    item(cfg, "m3", merge=DAY, records={"gates": [{"head": None, "time": DAY, "host": {"passed": 1, "failed": 0}},
                                                  {"head": "h3", "time": DAY, "host": {"passed": 1, "failed": 3}}]})
    item(cfg, "m4", merge=DAY, tier="Odd", work={"repo": "alpha"})
    events(cfg, ev("stop", "m1", text=f"{MARK} stop"), ev("stop", "m1"), ev("closed_by_hand", "gone", note=MARK),
           ev("gate_failed", "m2", head="h2"), ev("gate_failed", "m3", MONTH, head="h3"),
           ev("answer", "m1", by="owner", minutes=30), ev("answer", "m1", by="main", minutes=99),
           ev("answer", "gone", minutes=40), ev("answer", "m2", by="owner", minutes=None))
    return cfg


FULL_DAY = ["Merged 4: brick-inventory 2, alpha 1, workbench 1. Tier: Low 1, Medium 2, no data 1.",
            "Stopped or closed 2.",
            "Gates 6, 2 failed first.", "Rework rounds 1, escaped defects 1.", "Spend $3.50, 1.5 build hours.",
            "Owner waits 3, median 35 min.", "Value delivered: 12 across 2 items (spec 12), no Value: 2."]


def test_each_line_of_a_full_day(full, tmp_path):
    s = sections(build(full, tmp_path))
    assert s["Last day"] == s["Last week"] == FULL_DAY
    assert s["Last month"][2:5] == ["Gates 7, 3 failed first.", "Rework rounds 2, escaped defects 1.",
                                    "Spend $13.50, 1.5 build hours."]


def test_each_count_links_to_its_list(full, tmp_path):
    section = card(build(full, tmp_path)).split("<h3>Last day</h3>")[1].split("<h3>")[0]
    links = re.findall(r'<a href="([^"]*)">(.*?)</a>', section)
    p = "summary-day.html#"
    assert links == [(p + "merged", n) for n in ("4", "2", "1", "1", "1", "2", "1")] + [
        (p + "stopped", "2"), (p + "gates", "6"), (p + "gates", "2"), (p + "rework", "1"), (p + "rework", "1"),
        (p + "spend", "$3.50"), (p + "waits", "3"), (p + "value", "2 items"), (p + "value", "2")]
    assert all(not urlsplit(h).scheme and not urlsplit(h).netloc for h in re.findall(r'href="([^"]*)"', card(
        tmp_path / "pages")))


def test_gates_and_waits_from_the_first_gate_event_on(cfg, tmp_path):
    cut = "2026-11-28T10:00:00Z"
    item(cfg, "g1", records={"gates": [{"head": "a", "time": "2026-11-28T08:00:00Z", "host": {"failed": 1}},
                                       {"head": "c", "time": "2026-11-28T11:00:00Z", "host": {"failed": 1}}]})
    events(cfg, ev("gate_failed", "g1", "2026-11-28T09:00:00Z", head="b"),
           ev("gate", "g1", cut, attempt=1, result="fail", head="c"),
           ev("gate", "g1", "2026-11-28T11:00:00Z", attempt=2, result="fail", head="c"),
           ev("gate", "g2", "2026-11-28T12:00:00Z", attempt=1, result="pass"),
           ev("gate", "g2", "2026-11-28T13:00:00Z", attempt=1, result="error"),
           ev("gate_failed", "g2", "2026-11-28T14:00:00Z", head="d"),  # from the first gate event on: not counted
           ev("wait_end", "g1", minutes=10, how="timeout"), ev("wait_end", "g1", minutes=50, how="answer"),
           ev("wait_end", "g2", minutes="x"))
    assert day(build(cfg, tmp_path)) == ["Gates 6, 4 failed first.", "Owner waits 2, median 10 min."]


@pytest.mark.parametrize("fields, evs, lines", [
    ({"records": {"gates": [{"head": "a", "time": DAY, "host": {"failed": 0}}]}}, [], ["Gates 1."]),
    ({"records": {"gates": [{"head": None, "time": DAY, "host": {"failed": 1}},  # a null head is 1 head value
                            {"time": "2026-11-28T13:00:00Z", "host": {"failed": 1}}]}},
     [], ["Gates 2, 1 failed first."]),
    ({"records": {"defects": [{"time": DAY}]}}, [], ["Escaped defects 1."]),
    ({"runs": [("rework", {"end": DAY})]}, [], ["Rework rounds 1."]),
    ({"runs": [("builder", {"end": DAY, "usd": 0, "seconds": 0})]}, [], ["No activity."]),  # no Spend line
    ({"runs": [("builder", {"end": DAY, "seconds": 360})]}, [], ["Spend $0.00, 0.1 build hours."]),
    ({}, [ev("answer", "1", by="owner", minutes=None)], ["Owner waits 1."]),
    ({}, [ev("answer", "1", minutes=34), ev("answer", "1", minutes=35)], ["Owner waits 2, median 35 min."]),  # 34.5
    ({"merge": DAY, "value": {"points": 5}}, [], ["Merged 1: workbench 1. Tier: Medium 1.",
                                                  "Value delivered: 5 across 1 item (spec 5)."]),
    ({"merge": DAY, "value": {"points": 0}}, [], ["Merged 1: workbench 1. Tier: Medium 1.",
                                                  "Value delivered: 0 across 1 item (spec 0)."]),
    ({"merge": DAY, "tier": None}, [], ["Merged 1: workbench 1. Tier: no data 1.", "Value delivered: no Value: 1."])])
def test_a_part_or_line_with_0_is_left_out(cfg, tmp_path, fields, evs, lines):
    item(cfg, "1", **fields)
    events(cfg, *evs)
    assert day(build(cfg, tmp_path)) == lines


@pytest.mark.parametrize("raw, fields, lines", [
    (None, {}, ["No activity."]),  # no events.jsonl
    (b"\xff\n" + json.dumps(ev("stop", "1")).encode(), {}, ["No activity."]),  # not UTF-8: as missing
    (b'not json\n[1]\n{"kind": "stop", "item": "1", "time": 5}\n{"kind": "stop", "item": "1", "time": "now"}\n'
     b'{"kind": "stop", "item": 7, "time": "2026-11-28T12:00:00Z"}\n{"kind": "answer", "item": "1", "minutes": "5",'
     b' "time": "2026-11-28T12:00:00Z"}', {}, ["Owner waits 1."]),
    (None, {"merge": DAY, "value": {"points": "5"}}, ["Merged 1: workbench 1. Tier: Medium 1.",
                                                     "Value delivered: no Value: 1."]),
    (None, {"merge": 5, "records": {"gates": {"head": "a"}, "defects": [1, {"time": 5}]}}, ["No activity."]),
    (None, {"runs": [("builder", {"end": DAY, "usd": "x", "seconds": float("nan")})]}, ["No activity."]),
    (None, {"records": {"gates": [{"head": "a", "time": DAY, "host": "x"}]}}, ["Gates 1."]),
    (json.dumps(ev("answer", "1", minutes=10 ** 400)).encode(),  # an int above the float range
     {"records": {"gates": [{"time": DAY, "host": {"failed": 10 ** 400}}]}}, ["Gates 1.", "Owner waits 1."])])
def test_bad_data_is_not_counted_and_never_stops_the_build(cfg, tmp_path, raw, fields, lines):
    item(cfg, "1", **fields)
    if raw is not None:
        (state.home(cfg) / "events.jsonl").write_bytes(raw)
    assert day(build(cfg, tmp_path)) == lines


def test_the_list_pages(full, tmp_path):
    out = build(full, tmp_path)
    names = sorted(p.name for p in out.glob("summary-*"))
    assert names == ["summary-all.html", "summary-day.html", "summary-month.html", "summary-week.html"]
    assert set(names) <= set((out / ".wb-pages").read_text(encoding="utf-8").split("\n"))
    text = (out / "summary-day.html").read_text(encoding="utf-8")
    assert "<title>Summary: Last day</title>" in text
    shown = set(re.findall(r"<tr><td>.*?</td></tr>", (out / "stage-delivery.html").read_text(encoding="utf-8")))
    parts = re.findall(r'<h2 id="(\w+)">(.*?)</h2>\n(.*?)(?=<h2|</main>)', text, re.S)
    assert [(k, h) for k, h, _ in parts] == [
        ("merged", "Merged"), ("stopped", "Stopped or closed"), ("gates", "Gates"),
        ("rework", "Rework and escaped defects"), ("spend", "Spend"), ("waits", "Owner waits"),
        ("value", "Value delivered")]
    rows = {k: re.findall(r"<tr><td>.*?</td></tr>", body) for k, _, body in parts}
    assert all(set(r) <= shown for k, r in rows.items() if k != "value")  # as the status pages show them
    ids = {k: [re.match(r"<tr><td>(\w+)</td>", r)[1] for r in rs] for k, rs in rows.items()}
    assert ids == {"merged": ["m1", "m2", "m3", "m4"], "stopped": ["m1"], "gates": ["m1", "m2", "m3"],
                   "rework": ["m1", "m2"], "spend": ["m1"], "waits": ["m1", "m2"],
                   "value": ["m1", "m2", "m3", "m4"]}  # not "gone": no state


def test_a_list_page_only_for_a_window_with_a_line_and_none_for_no_rows(cfg, tmp_path):
    events(cfg, ev("stop", "gone", MONTH))
    out = build(cfg, tmp_path)
    assert sorted(p.name for p in out.glob("summary-*")) == ["summary-month.html"]
    assert "summary-day.html" not in (out / ".wb-pages").read_text(encoding="utf-8")
    assert '<h2 id="stopped">Stopped or closed</h2>\n<p>None.</p>\n' in (out / "summary-month.html").read_text(
        encoding="utf-8")


def test_no_title_or_text_on_the_card_or_a_list_page(full, tmp_path):
    out = build(full, tmp_path)
    assert MARK in (state.home(full) / "events.jsonl").read_text(encoding="utf-8")
    for name in ("results.html", "summary-day.html", "summary-week.html", "summary-month.html", "summary-all.html"):
        assert MARK not in (out / name).read_text(encoding="utf-8"), name


def test_the_readme_describes_the_summary():
    row = next(ln for ln in (ROOT / "wb" / "README.md").read_text(encoding="utf-8").splitlines()
               if ln.startswith("| `pages` |"))
    for need in ("card `Summary`", "`Through <Mon D>.`", "`Last day`", "`Last week`", "`Last month`",
                 "last local midnight", "UTC arithmetic", "`summary-<window>.html`", "`No activity.`", "`All time`",
                 "All time:", "`summary-all.html`", "`#value`"):
        assert need in row, need


@pytest.mark.parametrize("values, window_value, all_value", [
    ([{"points": 5}], "5 across 1 item (spec 5)", "5 across 1 merged item (spec 5)"),
    ([{"points": 5}, {"points": 4, "estimated": True}],
     "9 across 2 items (spec 5, estimated 4 across 1)", "9 across 2 merged items (spec 5, estimated 4)"),
    ([{"points": 4, "estimated": True}], "4 across 1 item (estimated 4 across 1)",
     "4 across 1 merged item (estimated 4)"),
    ([{"points": 0, "estimated": True}, {"points": True, "estimated": True}],
     "0 across 1 item (estimated 0 across 1), no Value: 1", "0 across 2 merged items (estimated 0), no Value: 1"),
    ([{"points": 0, "estimated": "true"}, {"points": 0, "estimated": 1}, {"points": "5", "estimated": True}],
     "0 across 2 items (spec 0), no Value: 1", "0 across 3 merged items (spec 0), no Value: 1"),
    ([{}], "no Value: 1", "0 across 1 merged item, no Value: 1"),
])
def test_the_value_line_splits_spec_and_estimated(cfg, tmp_path, values, window_value, all_value):
    for n, value in enumerate(values):
        item(cfg, str(n + 1), merge=DAY, value=value)
    s = sections(build(cfg, tmp_path))
    assert (s["Last day"][-1], s.get("All time")) == (
        f"Value delivered: {window_value}.", [f"All time: Value {all_value}."])


def test_all_time_counts_each_merged_item_before_the_end(cfg, tmp_path):
    for id_, time, points in (
        ("recent", DAY, 5), ("old", "2026-09-01T12:00:00Z", 7),
        ("at-end", "2026-11-29T06:00:00Z", 9), ("future", NOW, 11), ("invalid", "now", 13),
    ):
        item(cfg, id_, merge=time, value={"points": points})
    out = build(cfg, tmp_path)
    s = sections(out)
    assert list(s)[-1] == "All time"
    assert s["All time"] == ["All time: Value 12 across 2 merged items (spec 12)."]
    assert s["Last month"][-1] == "Value delivered: 5 across 1 item (spec 5)."
    assert "<td>old</td>" in (out / "summary-all.html").read_text(encoding="utf-8")
    assert "<td>old</td>" not in (out / "summary-month.html").read_text(encoding="utf-8")


def test_all_time_is_empty_without_merges(cfg, tmp_path):
    events(cfg, ev("stop", "gone"))
    out = build(cfg, tmp_path)
    assert sections(out).get("All time") == ["No activity."]
    assert not (out / "summary-all.html").exists()
    assert "summary-all.html" not in (out / ".wb-pages").read_text(encoding="utf-8").splitlines()
    assert 'id="value"' not in (out / "summary-day.html").read_text(encoding="utf-8")


def test_value_and_all_time_links(cfg, tmp_path):
    item(cfg, "1", merge=DAY, value={"points": 5})
    item(cfg, "2", merge=DAY, value={"points": 4, "estimated": True})
    item(cfg, "3", merge=DAY)
    html = card(build(cfg, tmp_path))
    for window in ("day", "week", "month"):
        link = f'summary-{window}.html#value'
        assert (f'<p>Value delivered: 9 across <a href="{link}">2 items</a> '
                f'(spec 5, estimated 4 across <a href="{link}">1</a>), no Value: <a href="{link}">1</a>.</p>') in html
    assert ('<p>All time: Value 9 across <a href="summary-all.html#value">3 merged items</a> '
            '(spec 5, estimated 4), no Value: <a href="summary-all.html#value">1</a>.</p>') in html


def test_the_value_table_of_a_list_page_and_summary_all(cfg, tmp_path):
    ado = "https://ado.example/items/"
    cfg["pages"]["ado_url"] = ado
    item(cfg, "2", merge=DAY, value={"points": 4, "estimated": True})
    item(cfg, "1", merge=DAY, value={"points": 5})
    item(cfg, "4", merge=DAY, value={"points": True, "estimated": True})
    item(cfg, "3", merge=DAY, value={"points": "5", "estimated": True})
    item(cfg, "5", merge=DAY)
    out = build(cfg, tmp_path)
    assert "summary-all.html" in (out / ".wb-pages").read_text(encoding="utf-8").splitlines()
    for window in ("day", "week", "month", "all"):
        html = (out / f"summary-{window}.html").read_text(encoding="utf-8")
        headings = re.findall(r'<h2 id="(\w+)">(.*?)</h2>', html)
        assert headings[-1] == ("value", "Value delivered")
        _, table = html.split('<h2 id="value">Value delivered</h2>\n')
        assert re.findall(r"<th[^>]*>(.*?)</th>", table) == ["Item", "Points", "Source"]
        assert re.findall(r"<tr><td>(.*?)</td><td>(.*?)</td><td>(.*?)</td></tr>", table) == [
            (f'<a href="{ado}{n}">{n}</a>', points, source)
            for n, points, source in [("1", "5", "spec"), ("2", "4", "estimated"),
                                      ("3", "none", "none"), ("4", "none", "none"), ("5", "none", "none")]
        ]
        if window == "all":
            assert "<title>Summary: All time</title>" in html
            assert headings == [("value", "Value delivered")]
