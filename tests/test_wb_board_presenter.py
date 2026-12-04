"""local image file for the presenter of the board card."""

from __future__ import annotations

import base64
import datetime as dt
import os
import re
import threading
from pathlib import Path

import pytest

from conftest import ROOT
from runner import UsageError
from wb import board, pages, state
from wb.cli import main
from wb_fakes import make_cfg

T0 = dt.datetime(2026, 11, 28, 12, 0, 0, tzinfo=dt.timezone.utc)
T0_STR = "2026-11-28T12:00:00Z"
PNG_SIG = b"\x89PNG\r\n\x1a\n"
REPO_SVG = (ROOT / "wb" / "static" / "board-presenter.svg").read_bytes()
IMG_RE = re.compile(
    r'<img class="board-presenter" src="data:([^;]+);base64,([A-Za-z0-9+/=]+)"'
    r' alt="Presenter of the active work board">'
)


def _render_board_card(tmp_path, monkeypatch, presenter_file: str | None = None, *, name: str = "pages") -> str:
    cfg, personas = make_cfg(tmp_path)
    if presenter_file is not None:
        cfg["board"] = {"presenter_file": presenter_file}
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)
    _make_managed_item(cfg)
    out = tmp_path / name
    assert main(["pages", "--out", str(out)], cfg=cfg, personas=personas) == 0
    return _card_body((out / "index.html").read_text(encoding="utf-8"), "Active work")


def _extract_presenter(card_html: str) -> tuple[str, bytes]:
    m = IMG_RE.search(card_html)
    assert m is not None, card_html
    return m.group(1), base64.b64decode(m.group(2))


def _make_managed_item(cfg: dict, item_id: str = "10", *, title: str = "Active item",
                       active: str = T0_STR) -> None:
    st = state.new(item_id)
    st.update(stage="build", status="running", title=title,
              limits={"usd": 100.0, "hours": 4.0, "rounds": 2})
    state.save(cfg, st)
    state.write_json(state.item_dir(cfg, item_id) / board.FILE,
                     {"batch": "b1", "session": "s1", "limit": 2, "active": active})


def _card_body(html_text: str, heading: str) -> str:
    return html_text.split(f'<section class="card">\n<h2>{heading}</h2>\n', 1)[1].split("</section>\n", 1)[0]


# AC 1: Setting


@pytest.mark.parametrize("board_cfg,expected", [
    (None, None),
    ({}, None),
    ({"presenter_file": ""}, None),
    ({"presenter_file": "/x.png"}, "/x.png"),
    ({"presenter_file": "~/presenter.png"}, "~/presenter.png"),
])
def test_settings_presenter_file_valid(board_cfg, expected):
    cfg = {} if board_cfg is None else {"board": board_cfg}
    got = board.settings(cfg)
    assert got["presenter_file"] == expected
    assert got["stale_hours"] == board.DEFAULT_STALE_HOURS
    assert got["quiet_hours"] == board.DEFAULT_QUIET_HOURS
    assert got["run_cap"] == board.DEFAULT_RUN_CAP
    assert got["hosts"] == {}


@pytest.mark.parametrize("bad", [1, 1.5, True, False, [], {}, None])
def test_settings_presenter_file_bad_type(bad):
    with pytest.raises(UsageError, match=r"^the config key board\.presenter_file must be a string$"):
        board.settings({"board": {"presenter_file": bad}})


def test_bad_presenter_file_behavior_matches_other_board_keys(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    cfg["board"] = {"presenter_file": 42}
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)
    # Stale item: must not be purged on bad config
    _make_managed_item(cfg, "10", active="2026-11-28T01:00:00Z")

    code = main(["board"], cfg=cfg, personas=personas)
    out, err = capsys.readouterr()
    assert code == 2 and out == ""
    assert err == "wb: the config key board.presenter_file must be a string\n"
    assert (state.item_dir(cfg, "10") / board.FILE).is_file()

    out_dir = tmp_path / "pages"
    code_p = main(["pages", "--out", str(out_dir)], cfg=cfg, personas=personas)
    out_p, err_p = capsys.readouterr()
    assert code_p == 0 and out_p == "" and err_p == ""
    body = _card_body((out_dir / "index.html").read_text(encoding="utf-8"), "Active work")
    assert body == pages.BAD_BOARD


# AC 2: Own file


def test_own_png_inlined(tmp_path, monkeypatch):
    png_bytes = PNG_SIG + b"\x00\x00\x00\rIHDR-synthetic-png-bytes"
    img = tmp_path / "presenter.png"
    img.write_bytes(png_bytes)
    body = _render_board_card(tmp_path, monkeypatch, str(img))
    media, decoded = _extract_presenter(body)
    assert media == "image/png"
    assert decoded == png_bytes


@pytest.mark.parametrize("filename,raw", [
    ("pic.svg", b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'),
    ("PIC.SVG", b'<svg viewBox="0 0 10 10"></svg>'),
    ("tiny.SvG", b"<svg>"),  # under 8 bytes
    ("one.svg", b"x"),       # 1 byte lower bound
])
def test_own_svg_inlined_any_case(tmp_path, monkeypatch, filename, raw):
    img = tmp_path / filename
    img.write_bytes(raw)
    body = _render_board_card(tmp_path, monkeypatch, str(img))
    media, decoded = _extract_presenter(body)
    assert media == "image/svg+xml"
    assert decoded == raw


def test_png_signature_beats_svg_name_and_works_without_extension(tmp_path, monkeypatch):
    raw_a = PNG_SIG + b"png-named-svg"
    f_svg = tmp_path / "actually.svg"
    f_svg.write_bytes(raw_a)
    media_a, decoded_a = _extract_presenter(_render_board_card(tmp_path, monkeypatch, str(f_svg), name="p1"))
    assert media_a == "image/png" and decoded_a == raw_a

    raw_b = PNG_SIG  # exact 8-byte signature
    f_noext = tmp_path / "presenter_blob"
    f_noext.write_bytes(raw_b)
    media_b, decoded_b = _extract_presenter(_render_board_card(tmp_path, monkeypatch, str(f_noext), name="p2"))
    assert media_b == "image/png" and decoded_b == raw_b


def test_tilde_path_expanded(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    raw = PNG_SIG + b"from-tilde-home"
    (home / "my-presenter.png").write_bytes(raw)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    body = _render_board_card(tmp_path, monkeypatch, "~/my-presenter.png")
    media, decoded = _extract_presenter(body)
    assert media == "image/png"
    assert decoded == raw


# AC 3: Fallback


def _assert_fallback(tmp_path, monkeypatch, capsys, presenter_file: str, *, name: str = "pages") -> None:
    cfg, personas = make_cfg(tmp_path)
    cfg["board"] = {"presenter_file": presenter_file}
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)
    _make_managed_item(cfg)
    out = tmp_path / name
    code = main(["pages", "--out", str(out)], cfg=cfg, personas=personas)
    out_s, err_s = capsys.readouterr()
    assert code == 0 and out_s == "" and err_s == ""
    body = _card_body((out / "index.html").read_text(encoding="utf-8"), "Active work")
    media, decoded = _extract_presenter(body)
    assert media == "image/svg+xml"
    assert decoded == REPO_SVG


def test_size_edge_131072_used_131073_fallback(tmp_path, monkeypatch, capsys):
    # PNG at exact limit (131072) -> used
    png_ok = PNG_SIG + b"A" * (131072 - len(PNG_SIG))
    p_ok = tmp_path / "ok.png"
    p_ok.write_bytes(png_ok)
    media, decoded = _extract_presenter(_render_board_card(tmp_path, monkeypatch, str(p_ok), name="p_png_ok"))
    assert media == "image/png" and decoded == png_ok

    # SVG at exact limit (131072) -> used
    svg_ok = b"<svg>" + b" " * (131072 - 11) + b"</svg>"
    assert len(svg_ok) == 131072
    s_ok = tmp_path / "ok.svg"
    s_ok.write_bytes(svg_ok)
    media_s, decoded_s = _extract_presenter(_render_board_card(tmp_path, monkeypatch, str(s_ok), name="p_svg_ok"))
    assert media_s == "image/svg+xml" and decoded_s == svg_ok

    # PNG at 131073 -> fallback
    p_big = tmp_path / "big.png"
    p_big.write_bytes(PNG_SIG + b"A" * (131073 - len(PNG_SIG)))
    _assert_fallback(tmp_path, monkeypatch, capsys, str(p_big), name="p_png_big")

    # SVG at 131073 -> fallback
    s_big = tmp_path / "big.svg"
    s_big.write_bytes(b"<svg>" + b" " * (131073 - 11) + b"</svg>")
    _assert_fallback(tmp_path, monkeypatch, capsys, str(s_big), name="p_svg_big")


def test_fallback_cases(tmp_path, monkeypatch, capsys):
    # Missing
    _assert_fallback(tmp_path, monkeypatch, capsys, str(tmp_path / "missing.png"), name="p_missing")

    # Directory (even with .svg suffix): rejected by S_ISREG before any read
    d = tmp_path / "dir.svg"
    d.mkdir()
    dir_reads: list[int] = []
    real_read = os.read

    def spy_dir_read(fd, n):
        dir_reads.append(n)
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", spy_dir_read)
    _assert_fallback(tmp_path, monkeypatch, capsys, str(d), name="p_dir")
    monkeypatch.setattr(os, "read", real_read)
    assert dir_reads == []

    # Non-regular device node (/dev/null)
    if Path("/dev/null").exists() and not Path("/dev/null").is_file():
        _assert_fallback(tmp_path, monkeypatch, capsys, "/dev/null", name="p_devnull")

    # Empty files (.png and .svg)
    empty_png = tmp_path / "empty.png"
    empty_png.write_bytes(b"")
    _assert_fallback(tmp_path, monkeypatch, capsys, str(empty_png), name="p_empty_png")
    empty_svg = tmp_path / "empty.svg"
    empty_svg.write_bytes(b"")
    _assert_fallback(tmp_path, monkeypatch, capsys, str(empty_svg), name="p_empty_svg")

    # Wrong types: .png without PNG signature, 7-byte partial PNG sig, JPEG, plain text
    for idx, (fname, content) in enumerate([
        ("fake.png", b"not a png at all"),
        ("short7.png", PNG_SIG[:7] + b"X"),
        ("photo.jpg", b"\xff\xd8\xff\xe0jpeg-bytes"),
        ("notes.txt", b"hello world"),
    ]):
        f = tmp_path / fname
        f.write_bytes(content)
        _assert_fallback(tmp_path, monkeypatch, capsys, str(f), name=f"p_type_{idx}")

    # Relative path (even when file exists in cwd)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rel.png").write_bytes(PNG_SIG + b"relative")
    _assert_fallback(tmp_path, monkeypatch, capsys, "rel.png", name="p_rel")
    _assert_fallback(tmp_path, monkeypatch, capsys, "./rel.png", name="p_dotrel")

    # Relative path after ~ expansion (HOME/USERPROFILE is relative and target exists under cwd)
    rel_home = tmp_path / "relative_home_dir"
    rel_home.mkdir()
    (rel_home / "rel.png").write_bytes(PNG_SIG + b"relative-tilde")
    monkeypatch.setenv("HOME", "relative_home_dir")
    monkeypatch.setenv("USERPROFILE", "relative_home_dir")
    _assert_fallback(tmp_path, monkeypatch, capsys, "~/rel.png", name="p_rel_home")

    # Unresolvable ~user
    _assert_fallback(tmp_path, monkeypatch, capsys, "~wb-no-such-user-99999/pic.png", name="p_tilde_user")

    # Path with NUL character
    _assert_fallback(tmp_path, monkeypatch, capsys, f"{tmp_path}/pic.png\x00extra", name="p_nul")
    _assert_fallback(tmp_path, monkeypatch, capsys, "\x00", name="p_nul_only")


def test_fallback_unreadable_file(tmp_path, monkeypatch, capsys):
    # Patched PermissionError (works under any uid)
    img = tmp_path / "secret.png"
    img.write_bytes(PNG_SIG + b"secret")
    real_open = os.open

    def deny(path, flags, *args, **kwargs):
        if str(path) == str(img):
            raise PermissionError("denied")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny)
    _assert_fallback(tmp_path, monkeypatch, capsys, str(img), name="p_patched_unreadable")
    monkeypatch.undo()

    # Real chmod 000 when not root
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        img2 = tmp_path / "chmod0.png"
        img2.write_bytes(PNG_SIG + b"chmod0")
        img2.chmod(0o000)
        try:
            _assert_fallback(tmp_path, monkeypatch, capsys, str(img2), name="p_chmod0")
        finally:
            img2.chmod(0o600)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no mkfifo on this platform")
def test_fallback_fifo_does_not_block(tmp_path, monkeypatch, capsys):
    fifo = tmp_path / "pipe.svg"
    os.mkfifo(fifo)
    done = threading.Event()
    errors: list[BaseException] = []

    def worker():
        try:
            _assert_fallback(tmp_path, monkeypatch, capsys, str(fifo), name="p_fifo")
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            done.set()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    assert done.wait(timeout=3.0), "FIFO path blocked wb pages"
    assert not errors, errors[0]


def test_large_file_not_read(tmp_path, monkeypatch, capsys):
    sparse = tmp_path / "huge.png"
    with sparse.open("wb") as f:
        f.write(PNG_SIG)
        f.truncate(1024 * 1024 * 1024)  # 1 GiB sparse file

    reads: list[int] = []
    real_read = os.read

    def spy_read(fd, n):
        data = real_read(fd, n)
        reads.append(len(data))
        return data

    monkeypatch.setattr(os, "read", spy_read)
    _assert_fallback(tmp_path, monkeypatch, capsys, str(sparse), name="p_sparse")
    assert sum(reads) == 0

    # Also verify bounded read if file grows after fstat (TOCTOU)
    big = tmp_path / "grew.png"
    big.write_bytes(PNG_SIG + b"X" * 200_000)
    real_fstat = os.fstat
    faked = []

    def small_fstat(fd):
        st = real_fstat(fd)
        if st.st_size == len(PNG_SIG) + 200_000:
            faked.append(1)
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                                   st.st_uid, st.st_gid, 100, st.st_atime, st.st_mtime, st.st_ctime))
        return st

    reads.clear()
    monkeypatch.setattr(os, "fstat", small_fstat)
    _assert_fallback(tmp_path, monkeypatch, capsys, str(big), name="p_grew")
    assert faked == [1]
    assert 0 < sum(reads) <= 131073


def test_fallback_when_repo_drawing_also_missing(tmp_path, monkeypatch, capsys):
    cfg, personas = make_cfg(tmp_path)
    cfg["board"] = {"presenter_file": str(tmp_path / "missing.png")}
    monkeypatch.setattr(board, "now", lambda: T0)
    monkeypatch.setattr(pages, "_utc", lambda: T0_STR)
    monkeypatch.setattr(pages, "PRESENTER_SVG", tmp_path / "no-repo-svg.svg")
    _make_managed_item(cfg)
    out = tmp_path / "pages_none"
    code = main(["pages", "--out", str(out)], cfg=cfg, personas=personas)
    out_s, err_s = capsys.readouterr()
    assert code == 0 and out_s == "" and err_s == ""
    body = _card_body((out / "index.html").read_text(encoding="utf-8"), "Active work")
    assert "Active item" in body and "<img" not in body


# AC 4: No leak


def test_path_not_leaked_in_pages_or_board(tmp_path, monkeypatch, capsys):
    marker = "presenter-private-marker-833"
    secret_dir = tmp_path / marker
    secret_dir.mkdir()

    valid_png = secret_dir / "own.png"
    valid_png.write_bytes(PNG_SIG + b"own-valid-png")
    valid_svg = secret_dir / "own.svg"
    valid_svg.write_bytes(b"<svg></svg>")
    sub_dir = secret_dir / "dir.svg"
    sub_dir.mkdir()
    empty_file = secret_dir / "empty.svg"
    empty_file.write_bytes(b"")
    big_file = secret_dir / "big.png"
    big_file.write_bytes(PNG_SIG + b"Z" * 131073)
    wrong_type = secret_dir / "wrong.jpg"
    wrong_type.write_bytes(b"\xff\xd8\xff\xe0")

    cases: list[tuple[str, object, bool]] = [
        ("valid_png", str(valid_png), True),
        ("valid_svg", str(valid_svg), True),
        ("missing", str(secret_dir / "missing.png"), False),
        ("dir", str(sub_dir), False),
        ("empty", str(empty_file), False),
        ("oversize", str(big_file), False),
        ("wrong_type", str(wrong_type), False),
        ("relative", f"{marker}/own.png", False),
        ("tilde_user", f"~{marker}-user/own.png", False),
        ("nul", f"{valid_png}\x00", False),
        ("bad_type", [str(valid_png)], False),
    ]
    if hasattr(os, "mkfifo"):
        fifo = secret_dir / "pipe.svg"
        os.mkfifo(fifo)
        cases.append(("fifo", str(fifo), False))

    for label, value, expect_own in cases:
        sub = tmp_path / f"case_{label}"
        sub.mkdir()
        cfg, personas = make_cfg(sub)
        cfg["board"] = {"presenter_file": value}
        monkeypatch.setattr(board, "now", lambda: T0)
        monkeypatch.setattr(pages, "_utc", lambda: T0_STR)
        _make_managed_item(cfg)

        out_dir = sub / "pages"
        code_p = main(["pages", "--out", str(out_dir)], cfg=cfg, personas=personas)
        out_p, err_p = capsys.readouterr()
        assert code_p == 0, label
        assert marker not in out_p and marker not in err_p, label
        index_html = (out_dir / "index.html").read_text(encoding="utf-8")
        assert marker not in index_html, label
        if expect_own:
            _, decoded = _extract_presenter(_card_body(index_html, "Active work"))
            assert decoded == Path(str(value)).read_bytes(), label

        code_b = main(["board"], cfg=cfg, personas=personas)
        out_b, err_b = capsys.readouterr()
        assert code_b == (2 if label == "bad_type" else 0), label
        assert marker not in out_b and marker not in err_b, label


# AC 5: Docs


def test_presenter_docs():
    import tomllib

    readme = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    commands = readme.split("\n## Commands\n", 1)[1].split("\n## ", 1)[0]
    board_rows = [line for line in commands.splitlines() if line.startswith("| `board` |")]
    assert len(board_rows) == 1
    assert "board.presenter_file" in board_rows[0]
    config_section = readme.split("\n## Config\n", 1)[1].split("\n## ", 1)[0]
    assert "`board.presenter_file`" in config_section

    example_path = ROOT / "config" / "workbench.example.toml"
    example_text = example_path.read_text(encoding="utf-8")
    board_block = example_text.split("[board]", 1)[1].split("\n[board.hosts]", 1)[0]
    assert "board.presenter_file" in board_block
    assert "/home/" not in board_block and "/Users/" not in board_block

    with example_path.open("rb") as f:
        example = tomllib.load(f)
    assert example["board"]["presenter_file"] == ""
    assert board.settings(example)["presenter_file"] is None



