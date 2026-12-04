"""board card of the status page, presenter image and flags."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path

import pytest

from wb import board, events, pages, run, state
from wb.cli import main
from wb_fakes import make_cfg

T0 = dt.datetime(2026, 11, 28, 12, 0, 0, tzinfo=dt.timezone.utc)
T0_STR = "2026-11-28T12:00:00Z"


def _tree_snapshot(root: Path) -> dict[str, bytes | None]:
    """Map every relative path under root to its file bytes (or None for directories)."""
    snap: dict[str, bytes | None] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        snap[rel] = p.read_bytes() if p.is_file() else None
    return snap


def _make_item(cfg: dict, item_id: str, *, stage: str = "build", status: str = "running",
               title: str | None = None, records: dict | None = None,
               open_step: dict | None = None, question: dict | None = None) -> dict:
    st = state.new(item_id)
    st.update(stage=stage, status=status, title=title if title is not None else f"Item {item_id}",
              limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    if records is not None:
        st["records"] = records
    if open_step is not None:
        st["open_step"] = open_step
    if question is not None:
        st["question"] = question
    state.save(cfg, st)
    return st


def _set_owner(cfg: dict, item_id: str, *, batch: str = "b1", session: str = "s1",
               limit: int | None = 2, active: str = T0_STR) -> None:
    state.write_json(state.item_dir(cfg, item_id) / board.FILE,
                     {"batch": batch, "session": session, "limit": limit, "active": active})


def _write_live_lock(cfg: dict, item_id: str) -> None:
    lock = run.lock_path(cfg, item_id)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(json.dumps({"pid": os.getpid(), "token": run.start_token(os.getpid())}), encoding="utf-8")


# AC 1: One read of the board


def test_snapshot_read_only_omits_purgeable_and_writes_nothing(tmp_path, monkeypatch):
    cfg, _ = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)

    # Stale item (6h+1s ago, no live lock)
    _make_item(cfg, "10", stage="build", status="running")
    _set_owner(cfg, "10", batch="b1", session="s1", active="2026-11-28T05:59:59Z")

    # Merged item
    _make_item(cfg, "20", stage="delivery", status="ready",
               records={"merge": {"sha": "a" * 40, "time": T0_STR, "by": "main"}})
    _set_owner(cfg, "20", batch="b1", session="s2", active=T0_STR)

    # Fresh item
    _make_item(cfg, "30", stage="build", status="running")
    _set_owner(cfg, "30", batch="b2", session="s3", limit=4, active="2026-11-28T11:30:00Z")

    home = state.home(cfg)
    before = _tree_snapshot(home)

    snap = board.snapshot(cfg, purge=False)
    assert _tree_snapshot(home) == before
    assert [m["id"] for m in snap["managed"]] == ["30"]
    assert snap["batches"] == [{"name": "b2", "ids": ["30"], "limit": "4", "runs": 0}]
    assert not (state.item_dir(cfg, "10") / board.LOCK).exists()
    assert not (home / events.FILE).exists()

    # purge=True purges both and keeps 30
    snap_p = board.snapshot(cfg, purge=True)
    assert [m["id"] for m in snap_p["managed"]] == ["30"]
    assert not (state.item_dir(cfg, "10") / board.FILE).exists()
    assert not (state.item_dir(cfg, "20") / board.FILE).exists()
    assert (state.item_dir(cfg, "30") / board.FILE).is_file()
    evs = [json.loads(x) for x in (home / events.FILE).read_text(encoding="utf-8").splitlines()]
    assert [(e["item"], e["kind"], e["reason"]) for e in evs] == [
        ("10", "owner_purged", "stale"),
        ("20", "owner_purged", "merged"),
    ]


def _card_body(html_text: str, heading: str) -> str:
    return html_text.split(f'<section class="card">\n<h2>{heading}</h2>\n', 1)[1].split("</section>\n", 1)[0]


def test_pages_writes_nothing_to_the_state_home(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)

    # Stale owned item (6h+1s ago, no live lock)
    _make_item(cfg, "10", stage="build", status="running", title="Stale item")
    _set_owner(cfg, "10", batch="b1", session="s1", active="2026-11-28T05:59:59Z")

    # Merged owned item
    _make_item(cfg, "20", stage="delivery", status="ready", title="Merged item",
               records={"merge": {"sha": "a" * 40, "time": T0_STR, "by": "main"}})
    _set_owner(cfg, "20", batch="b1", session="s2", active=T0_STR)

    # Fresh owned item
    _make_item(cfg, "30", stage="build", status="running", title="Fresh item")
    _set_owner(cfg, "30", batch="b2", session="s3", limit=4, active="2026-11-28T11:30:00Z")

    home = state.home(cfg)
    before = _tree_snapshot(home)
    out = tmp_path / "pages"
    assert main(["pages", "--out", str(out)], cfg=cfg, personas=personas) == 0
    assert _tree_snapshot(home) == before
    assert not (state.item_dir(cfg, "10") / board.LOCK).exists()
    assert not (home / events.FILE).exists()
    assert (state.item_dir(cfg, "10") / board.FILE).is_file()
    assert (state.item_dir(cfg, "20") / board.FILE).is_file()

    body = _card_body((out / "index.html").read_text(encoding="utf-8"), "Active work")
    assert "Fresh item" in body
    assert "Stale item" not in body
    assert "Merged item" not in body

    # `wb board` on the same home purges both and appends 2 owner_purged events
    assert main(["board"], cfg=cfg, personas=personas) == 0
    capsys.readouterr()
    assert not (state.item_dir(cfg, "10") / board.FILE).exists()
    assert not (state.item_dir(cfg, "20") / board.FILE).exists()
    evs = [json.loads(x) for x in (home / events.FILE).read_text(encoding="utf-8").splitlines()]
    assert [(e["item"], e["kind"], e["reason"]) for e in evs] == [
        ("10", "owner_purged", "stale"),
        ("20", "owner_purged", "merged"),
    ]


# AC 4: Active work card


def test_the_active_work_card(tmp_path, monkeypatch):
    import re
    from tests.test_wb_theme import contrast, modes

    cfg, personas = make_cfg(tmp_path)
    cfg["board"] = {"stale_hours": 6, "quiet_hours": 2, "run_cap": 8, "hosts": {"fake-builder": "host-a"}}
    cfg["gate"] = {"hosts": ["h1", "h2"]}
    cfg["pages"] = {"ado_url": "https://ado.example/proj/_workitems/edit/", "time_zone": "UTC"}
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)

    # Item 10: unflagged, live run, PR record + remote (must NOT show PR link in board card), evil title, event
    st10 = _make_item(cfg, "10", stage="build", status="running", title='<b>&"evil</b>',
                      open_step={"runner": "fake-builder"},
                      records={"pr": {"number": 77, "time": T0_STR}})
    st10["remote"] = {"url": "https://github.com/org/repo.git", "base_sha": "a" * 40}
    state.save(cfg, st10)
    _set_owner(cfg, "10", batch="alpha", session="s1", limit=5, active="2026-11-28T11:30:00Z")
    _write_live_lock(cfg, "10")

    # Item 20: flagged waiting on owner (2h15m)
    _make_item(cfg, "20", stage="build", status="waiting", title="Wait item",
               question={"case": 2, "text": "Which?"})
    _set_owner(cfg, "20", batch="alpha", session="s2", limit=None, active="2026-11-28T09:45:00Z")

    # Item 30: flagged owner silent, run active (3h00m)
    _make_item(cfg, "30", stage="review", status="running", title="Silent run")
    _set_owner(cfg, "30", batch="beta", session="s3", limit=None, active="2026-11-28T09:00:00Z")
    _write_live_lock(cfg, "30")

    # Item 40: flagged quiet (4h05m)
    _make_item(cfg, "40", stage="build", status="running", title="Quiet item")
    _set_owner(cfg, "40", batch="beta", session="s4", limit=None, active="2026-11-28T07:55:00Z")

    (state.home(cfg) / events.FILE).write_text(
        json.dumps({"v": 1, "time": "2026-11-28T11:45:00Z", "kind": "step_start", "item": "10"}) + "\n",
        encoding="utf-8",
    )

    out = tmp_path / "pages"
    assert main(["pages", "--out", str(out)], cfg=cfg, personas=personas) == 0
    text = (out / "index.html").read_text(encoding="utf-8")

    # First card, after <p>Items: 4</p> and before owner line and Stage
    cards = re.findall(r'<section class="card">\n<h2>(.*?)</h2>\n(.*?)</section>\n', text, re.S)
    assert cards[0][0] == "Active work"
    assert text.index("<p>Items: 4</p>") < text.index("<h2>Active work</h2>") < text.index("<p>Needs your input:")
    assert text.index("<h2>Active work</h2>") < text.index("<h2>Stage</h2>")

    body = cards[0][1]
    assert body.startswith("<p>Flagged items: 3</p>\n")
    assert "style=" not in body

    # 11 headings in exact order
    ths = re.findall(r"<th>(.*?)</th>", body)
    assert ths == ["Item", "Title", "Stage", "Status", "State", "Batch", "Session", "On", "Tests", "Last event", "Flag"]

    # Rows sorted by id
    trs = re.findall(r"<tr><td>(.*?)</td></tr>", body)
    assert len(trs) == 4
    cells = [r.split("</td><td>") for r in trs]

    # Row 10: ADO link, NO PR link, escaped title, badges, local_time, no flag (-)
    assert cells[0] == [
        '<a href="https://ado.example/proj/_workitems/edit/10">10</a>',
        "&lt;b&gt;&amp;&quot;evil&lt;/b&gt;",
        '<span class="badge">build</span>',
        '<span class="badge">running</span>',
        "running",
        "alpha",
        "s1",
        "host-a",
        "h1,h2",
        '<time datetime="2026-11-28T11:45:00Z">Nov 28, 11:45 AM UTC</time>',
        "-",
    ]
    assert "PR 77" not in body
    assert '<b>&"evil</b>' not in body

    # Row 20: waiting-on-owner flag
    assert cells[1][0] == '<a href="https://ado.example/proj/_workitems/edit/20">20</a>'
    assert cells[1][9] == "-"
    assert cells[1][10] == '<span class="flag flag-waiting">waiting on owner (2h15m)</span>'

    # Row 30: owner-silent-run-active flag
    assert cells[2][10] == '<span class="flag flag-silent">owner silent, run active (3h00m)</span>'

    # Row 40: quiet flag
    assert cells[3][10] == '<span class="flag flag-quiet">quiet (4h05m)</span>'

    # Batch lines (sorted by name, ids sorted) and Runs total
    assert (
        "<p>Batch alpha: items 10,20, limit 5, runs 1</p>\n"
        "<p>Batch beta: items 30,40, limit -, runs 1</p>\n"
        "<p>Runs total: 2/8</p>\n"
    ) in body

    # Flag CSS rules use tokens only and pass WCAG AA (>= 4.5:1) on both themes
    for cls in (".flag", ".flag-quiet", ".flag-silent", ".flag-waiting"):
        assert cls in pages.STYLE
    light, dark = modes()
    for mode in (light, dark):
        assert contrast(mode["--badge-fg"], mode["--badge-bg"]) >= 4.5
        assert contrast(mode["--series-2"], mode["--surface"]) >= 4.5
        assert contrast(mode["--mark"], mode["--surface"]) >= 4.5


# AC 5: Empty and bad config


def test_empty_card(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)
    _make_item(cfg, "10", stage="build", status="running", title="Unmanaged")

    out = tmp_path / "pages"
    assert main(["pages", "--out", str(out)], cfg=cfg, personas=personas) == 0
    body = _card_body((out / "index.html").read_text(encoding="utf-8"), "Active work")
    img = pages._presenter_img(None)
    assert img.startswith('<img class="board-presenter" src="data:image/svg+xml;base64,')
    assert body == (
        '<div class="board-body">\n<div class="board-table">\n'
        '<p>No active Mr Meeseeks work.</p>\n</div>\n'
        f'{img}</div>\n'
    )
    for absent in ("Flagged items", "<table", "Batch ", "Runs total"):
        assert absent not in body


def test_empty_card_with_owner_file(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    img_path = tmp_path / "presenter.png"
    img_path.write_bytes(pages.PNG_SIG + b"\x00\x00\x00\rIHDR-empty-card")
    cfg["board"] = {"presenter_file": str(img_path)}
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)
    _make_item(cfg, "10", stage="build", status="running", title="Unmanaged")

    out = tmp_path / "pages"
    assert main(["pages", "--out", str(out)], cfg=cfg, personas=personas) == 0
    body = _card_body((out / "index.html").read_text(encoding="utf-8"), "Active work")
    img = pages._presenter_img(str(img_path))
    assert "data:image/png;base64," in img
    assert body == (
        '<div class="board-body">\n<div class="board-table">\n'
        '<p>No active Mr Meeseeks work.</p>\n</div>\n'
        f'{img}</div>\n'
    )
    for absent in ("Flagged items", "<table", "Batch ", "Runs total"):
        assert absent not in body


def test_empty_card_with_purgeable_owner_only_writes_nothing(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)
    _make_item(cfg, "10", stage="build", status="running", title="Stale item")
    _set_owner(cfg, "10", batch="b1", session="s1", active="2026-11-28T05:59:59Z")
    _make_item(cfg, "20", stage="delivery", status="ready", title="Merged item",
               records={"merge": {"sha": "a" * 40, "time": T0_STR, "by": "main"}})
    _set_owner(cfg, "20", batch="b1", session="s2", active=T0_STR)

    home = state.home(cfg)
    before = _tree_snapshot(home)
    out = tmp_path / "pages"
    assert main(["pages", "--out", str(out)], cfg=cfg, personas=personas) == 0
    assert _tree_snapshot(home) == before
    assert not (home / events.FILE).exists()
    body = _card_body((out / "index.html").read_text(encoding="utf-8"), "Active work")
    img = pages._presenter_img(None)
    assert "data:image/svg+xml;base64," in img
    assert body == (
        '<div class="board-body">\n<div class="board-table">\n'
        '<p>No active Mr Meeseeks work.</p>\n</div>\n'
        f'{img}</div>\n'
    )
    for absent in ("Flagged items", "<table", "Batch ", "Runs total"):
        assert absent not in body


def test_empty_card_no_presenter(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)
    monkeypatch.setattr(pages, "PRESENTER_SVG", tmp_path / "missing.svg")
    expected = (
        '<div class="board-body">\n<div class="board-table">\n'
        '<p>No active Mr Meeseeks work.</p>\n</div>\n</div>\n'
    )

    for idx, board_cfg in enumerate((None, {"presenter_file": str(tmp_path / "missing.png")})):
        sub = tmp_path / f"case_{idx}"
        sub.mkdir()
        cfg, personas = make_cfg(sub)
        if board_cfg is not None:
            cfg["board"] = board_cfg
        _make_item(cfg, "10", stage="build", status="running", title="Unmanaged")
        out = sub / "pages"
        code = main(["pages", "--out", str(out)], cfg=cfg, personas=personas)
        out_s, err_s = capsys.readouterr()
        assert code == 0 and out_s == "" and err_s == ""
        body = _card_body((out / "index.html").read_text(encoding="utf-8"), "Active work")
        assert body == expected
        assert "<img" not in body


@pytest.mark.parametrize("bad_board", [
    "x",
    {"stale_hours": 0},
    {"quiet_hours": 0},
    {"run_cap": 0},
    {"hosts": ["h1"]},
])
@pytest.mark.parametrize("has_managed", [True, False], ids=["with-managed", "no-managed"])
def test_bad_board_config(tmp_path, monkeypatch, capsys, bad_board, has_managed):
    cfg, personas = make_cfg(tmp_path)
    cfg["board"] = bad_board
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)
    _make_item(cfg, "10", stage="build", status="running", title="Item 10")
    if has_managed:
        _set_owner(cfg, "10", batch="b1", session="s1", active=T0_STR)

    out = tmp_path / "pages"
    code = main(["pages", "--out", str(out)], cfg=cfg, personas=personas)
    out_s, err_s = capsys.readouterr()
    assert code == 0 and out_s == "" and err_s == ""
    text = (out / "index.html").read_text(encoding="utf-8")
    body = _card_body(text, "Active work")
    assert body == "<p>The [board] config is bad.</p>\n"
    assert "<img" not in body
    for heading in ("Status", "Stage", "Usage", "Waits"):
        assert f"<h2>{heading}</h2>" in text


# AC 6: Presenter image


def test_presenter_svg_file_rules_and_contrast():
    import re
    import xml.etree.ElementTree as ET
    from conftest import ROOT
    from tests.test_wb_theme import contrast, modes

    svg_path = ROOT / "wb" / "static" / "board-presenter.svg"
    assert svg_path.is_file()
    raw = svg_path.read_bytes()
    assert 0 < len(raw) <= 8192

    text = raw.decode("utf-8")
    root = ET.fromstring(text)
    assert root.tag == "{http://www.w3.org/2000/svg}svg"

    lower = text.lower()
    for forbidden in ("<text", "<script", "<foreignobject", "href", "url("):
        assert forbidden not in lower, forbidden
    assert not re.search(r"\bon[a-z]+\s*=", lower)
    stripped = text.replace('xmlns="http://www.w3.org/2000/svg"', "")
    assert "http" not in stripped.lower()

    # Outer silhouette colours have >= 3:1 contrast against both light and dark --surface
    light, dark = modes()
    outer_colours = sorted(set(re.findall(r"#[0-9a-fA-F]{6}", text)) - {"#e8edf5", "#1f2937"})
    assert outer_colours
    for col in outer_colours:
        assert contrast(col, light["--surface"]) >= 3.0, (col, "light")
        assert contrast(col, dark["--surface"]) >= 3.0, (col, "dark")


def test_presenter_embedded_in_card_and_css(tmp_path, monkeypatch):
    import base64
    import re
    from conftest import ROOT

    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)
    _make_item(cfg, "10", stage="build", status="running", title="Active item")
    _set_owner(cfg, "10", batch="b1", session="s1", active=T0_STR)

    out = tmp_path / "pages"
    assert main(["pages", "--out", str(out)], cfg=cfg, personas=personas) == 0
    body = _card_body((out / "index.html").read_text(encoding="utf-8"), "Active work")

    m = re.search(r'<img class="board-presenter" src="data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)"'
                  r' alt="Presenter of the active work board">', body)
    assert m is not None
    expected_bytes = (ROOT / "wb" / "static" / "board-presenter.svg").read_bytes()
    assert base64.b64decode(m.group(1)) == expected_bytes

    # CSS: flex layout, min-width: 0 on table wrapper, @media (max-width: 600px) hides presenter after dark media
    assert ".board-body" in pages.STYLE and "display: flex;" in pages.STYLE
    assert re.search(r"\.board-table\s*\{[^}]*min-width:\s*0;", pages.STYLE)
    assert re.search(r"@media\s*\(max-width:\s*600px\)\s*\{\s*\.board-presenter\s*\{\s*display:\s*none;\s*\}\s*\}",
                     pages.STYLE)
    assert pages.STYLE.index("@media (prefers-color-scheme: dark)") < pages.STYLE.index("@media (max-width: 600px)")


def test_presenter_missing_or_unreadable_still_renders_card(tmp_path, monkeypatch):
    cfg, personas = make_cfg(tmp_path)
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)
    _make_item(cfg, "10", stage="build", status="running", title="Active item")
    _set_owner(cfg, "10", batch="b1", session="s1", active=T0_STR)

    # Missing file
    monkeypatch.setattr(pages, "PRESENTER_SVG", tmp_path / "missing.svg")
    out1 = tmp_path / "pages1"
    assert main(["pages", "--out", str(out1)], cfg=cfg, personas=personas) == 0
    body1 = _card_body((out1 / "index.html").read_text(encoding="utf-8"), "Active work")
    assert "Active item" in body1 and "<img" not in body1

    # Unreadable file
    monkeypatch.undo()
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)
    real_read_bytes = Path.read_bytes

    def fail_svg(self):
        if self.name == "board-presenter.svg":
            raise PermissionError("denied")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fail_svg)
    out2 = tmp_path / "pages2"
    assert main(["pages", "--out", str(out2)], cfg=cfg, personas=personas) == 0
    body2 = _card_body((out2 / "index.html").read_text(encoding="utf-8"), "Active work")
    assert "Active item" in body2 and "<img" not in body2


# AC 7: Docs


def test_docs():
    import tomllib
    from conftest import ROOT
    from wb import cli

    readme = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    commands = readme.split("\n## Commands\n", 1)[1].split("\n## ", 1)[0]
    assert "python -m wb board [--all]" in commands and "python -m wb board [--all]" in cli.__doc__
    assert "python -m wb board --flagged" in commands and "python -m wb board --flagged" in cli.__doc__

    board_rows = [line for line in commands.splitlines() if line.startswith("| `board` |")]
    assert len(board_rows) == 1
    row = board_rows[0]
    for token in ("--flagged", "quiet", "owner-silent-run-active", "waiting-on-owner",
                  "board.quiet_hours", "Active work"):
        assert token in row, token

    config_section = readme.split("\n## Config\n", 1)[1].split("\n## ", 1)[0]
    assert "`board.quiet_hours`" in config_section

    example_path = ROOT / "config" / "workbench.example.toml"
    with example_path.open("rb") as f:
        example = tomllib.load(f)
    assert example["board"]["quiet_hours"] == 2
