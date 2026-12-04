"""every display place formats large token and item counts with thousands separators."""

from __future__ import annotations

import datetime as dt
import io
import json
import sys
from pathlib import Path

import pytest

from conftest import ROOT
from runner import reference
from wb import notify, pages, state, tokens
from wb.cli import main
from wb_fakes import make_cfg

sys.path.insert(0, str(ROOT / "cost"))
import session_usage  # noqa: E402

N = 123456789
SEP = "123,456,789"
SSH = "#!/bin/sh\ncat > /dev/null\n"


def _write_run(cfg: dict, item_id: str, run: str, data: dict) -> Path:
    folder = state.home(cfg) / item_id / "runs" / run
    folder.mkdir(parents=True)
    (folder / "counters.json").write_text(json.dumps(data), encoding="utf-8")
    return folder


def _run_place(place: str, tmp_path: Path, monkeypatch, capsys) -> str:
    cfg, personas = make_cfg(tmp_path)
    cfg["pages"]["time_zone"] = "UTC"
    cfg["notify"] = {**cfg["notify"], "command": ["unused"]}
    step = {"start": "2026-11-25T10:00:00Z", "end": "2026-11-25T10:05:00Z", "adapter": "claude",
            "model": "m-a", "input_tokens": N, "output_tokens": 2000, "cache_read_tokens": 3000,
            "cache_write_tokens": 4000, "usd": 1234.56, "seconds": 1200}
    folder = _write_run(cfg, "11", "001-builder", step)
    st = state.new("11")
    st["steps"] = [{"n": 1, "role": "builder", "run_folder": str(folder)}]
    state.save(cfg, st)

    if place == "tokens.html":
        monkeypatch.setattr(pages, "_utc", lambda: "2026-11-25T12:00:00Z")
        out = tmp_path / "pages"
        assert main(["pages", "--out", str(out)], cfg=cfg, personas=personas) == 0
        return (out / "tokens.html").read_text(encoding="utf-8")

    if place == "results.html":
        monkeypatch.setattr(pages, "_utc", lambda: "2026-11-25T12:00:00Z")
        out = tmp_path / "pages"
        assert main(["pages", "--out", str(out)], cfg=cfg, personas=personas) == 0
        return (out / "results.html").read_text(encoding="utf-8")

    if place == "merge_line":
        return tokens.merge_line(cfg, st)

    if place == "weekly_body":
        pushes = []
        for key in ("weekly_day", "weekly_time"):
            cfg["tokens"].pop(key, None)
        tokens.weekly(cfg, {}, dt.datetime(2026, 11, 30, 7, 0, tzinfo=dt.timezone.utc),
                      lambda t, b, *_: pushes.append(b), None)
        return pushes[0]

    if place == "wb usage":
        assert main(["usage"], cfg=cfg, personas=personas) == 0
        return capsys.readouterr().out

    if place == "wb tokens":
        assert main(["tokens", "--by", "item"], cfg=cfg, personas=personas) == 0
        return capsys.readouterr().out

    if place == "TOKENS IMPORT":
        lines = "".join(json.dumps({"sessionId": f"S{i}", "timestamp": "2026-11-25T10:00:00Z", "model": "-",
                                    "batch": "b1", "role": "batch"}) + "\n" for i in range(1000)).encode("utf-8")
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(lines)))
        assert main(["tokens", "import"], cfg=cfg, personas=personas) == 0
        return capsys.readouterr().out

    if place == "TOKENS PUSH":
        home = tmp_path / "home"
        reg = home / ".config" / "workbench" / "token-sessions.toml"
        reg.parent.mkdir(parents=True)
        reg.write_text("".join(
            f'[[session]]\nid = "S{i}"\nhost = ""\nbatch = "b1"\nrole = "batch"\n\n' for i in range(1000)),
            encoding="utf-8")
        stub = tmp_path / "bin"
        stub.mkdir()
        (stub / "ssh").write_text(SSH, encoding="utf-8")
        (stub / "ssh").chmod(0o755)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("PATH", f"{stub}:{session_usage.os.environ['PATH']}")
        cfg["tokens"]["register_file"] = str(reg)
        cfg["pages"]["wb_host"] = "wb-host"
        assert session_usage.main(["push"], cfg=cfg) == 0
        return capsys.readouterr().out

    if place == "digest":
        conf = notify.settings(cfg)
        return notify.digest(cfg, conf, {"held": [], "merged": 1000},
                             dt.datetime(2026, 11, 25, 19, 0, tzinfo=dt.timezone.utc))

    if place == "reference.row":
        monkeypatch.setattr(reference, "ROOT", tmp_path)
        return reference.row("11", {**step, "runner": "fake", "status": "OK", "run_folder": str(folder)})

    raise AssertionError(f"unknown place: {place}")


PLACES = [
    ("tokens.html", SEP),
    ("results.html", SEP),
    ("merge_line", SEP),
    ("weekly_body", SEP),
    ("wb usage", SEP),
    ("wb tokens", SEP),
    ("TOKENS IMPORT", "added=1,000"),
    ("TOKENS PUSH", "1,000 records of 1,000 sessions"),
    ("digest", SEP),
    ("reference.row", SEP),
]


@pytest.mark.parametrize("place,expected", PLACES, ids=[p for p, _ in PLACES])
def test_all_places_format_large_counts_with_separators(place, expected, tmp_path, monkeypatch, capsys):
    out = _run_place(place, tmp_path, monkeypatch, capsys)
    assert expected in out
    if place == "digest":
        assert "Merged since the last digest: 1,000" in out and "Step spend today: $1,234.56" in out
