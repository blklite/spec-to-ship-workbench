"""the baseline of the secret guard. guard.baseline_file lists the hits that the owner reviewed
once, as <class> <kind> <path> <sha256 of the scan line>; a hit that 1 entry matches is accepted, any other hit
still waits. The kind is `ignored` (an ignored file) or `tracked` (the diff or a commit). Only a place with a path can be accepted. `wb guard-baseline <id>` prints the entries of the last wait.

A fake secret-scan.sh gives the hits: each scan line with HITA is an email, with HITB a user-path, and with
HITZ a hit at a line number past the end of the scan file.
"""

from __future__ import annotations

import hashlib
import json
import os
import tomllib
from pathlib import Path

import pytest

from conftest import ROOT
from wb import cli, machine, state
from wb_fakes import git, start

FAKE = """awk '/HITA/ {print "MESSAGE:" NR " email"; h=1}
/HITB/ {print "MESSAGE:" NR " user-path"; h=1}
/HITZ/ {print "MESSAGE:" NR + 100000 " email"; h=1}
END {exit h ? 1 : 0}' "$2"
"""


@pytest.fixture
def item(tmp_path, monkeypatch, bash):
    monkeypatch.setenv("WORKBENCH_BASH", bash)
    cfg, personas, _ = start(tmp_path, monkeypatch)
    fake_root = tmp_path / "fake-root"
    (fake_root / "scripts").mkdir(parents=True)
    (fake_root / "scripts" / "secret-scan.sh").write_text(FAKE, encoding="utf-8")
    monkeypatch.setattr("wb.guard.ROOT", fake_root)
    owner = tmp_path / "owner"  # outside the code clone, work.home and state.home
    owner.mkdir()
    return cfg, personas, Path(cfg["work"]["home"]) / "7", owner / "baseline.txt"


def stop(cfg, work, extra=()):
    st = state.load(cfg, "7")
    st["remote"] = {"base_sha": git(work, "rev-parse", "origin/main")}
    return machine.guard_stop(cfg, st, "the builder step", extra)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def use(cfg, file: Path, *entries: str) -> None:
    file.write_text("# reviewed by the owner\n\n" + "".join(e + "\n" for e in entries), encoding="utf-8")
    cfg["guard"] = {"baseline_file": str(file)}


def item_file(cfg, name: str) -> Path:
    return state.item_dir(cfg, "7") / name


@pytest.fixture
def two(item):
    """2 untracked files with 1 hit each: a.txt:1 email and b.txt:1 user-path."""
    cfg, personas, work, file = item
    (work / "a.txt").write_text("x HITA one\n", encoding="utf-8")
    (work / "b.txt").write_text("y HITB two\n", encoding="utf-8")
    return cfg, personas, work, file


# --- AC 1: the match ---

def test_all_hits_accepted_is_clean_and_writes_the_note(two):
    cfg, _, work, file = two
    use(cfg, file, f"email tracked a.txt {sha('x HITA one')}", f"user-path tracked b.txt {sha('y HITB two')}")
    assert stop(cfg, work) is None
    assert item_file(cfg, "guard.err").read_text(encoding="utf-8").endswith(
        "NOTE: 2 known hits accepted by the baseline\n")
    assert not item_file(cfg, "guard.hits").exists()


def test_one_new_hit_waits_with_only_it_and_the_accepted_count(two):
    cfg, _, work, file = two
    use(cfg, file, f"email tracked a.txt {sha('x HITA one')}")
    assert stop(cfg, work) == ("Before the builder step, the secret guard found 1 hits: b.txt:1 user-path"
                               f" (1 known hits accepted) (scan file: {item_file(cfg, 'guard.txt')}).")
    hits = [json.loads(h) for h in item_file(cfg, "guard.hits").read_text(encoding="utf-8").splitlines()]
    assert hits == [{"line": hits[0]["line"], "place": "b.txt:1", "class": "user-path",
                     "kind": "tracked", "path": "b.txt"}]
    assert "NOTE:" not in item_file(cfg, "guard.err").read_text(encoding="utf-8")


@pytest.mark.parametrize("entry", [
    f"email tracked a.txt {sha('x HITA other')}",  # the same path, other text
    f"email tracked b.txt {sha('x HITA one')}",  # another path, the same text
    f"email tracked a.tx {sha('x HITA one')}",  # a path that is a prefix of the place
    f"email tracked a.txt.old {sha('x HITA one')}",  # a path that the place is a prefix of
    f"user-path tracked a.txt {sha('x HITA one')}",  # another class
    f"email ignored a.txt {sha('x HITA one')}",  # another kind
], ids=["other-text", "other-path", "prefix-path", "longer-path", "other-class", "other-kind"])
def test_an_entry_that_differs_in_1_part_accepts_nothing(item, entry):
    cfg, _, work, file = item
    (work / "a.txt").write_text("x HITA one\n", encoding="utf-8")
    use(cfg, file, entry)
    assert stop(cfg, work).startswith("Before the builder step, the secret guard found 1 hits: a.txt:1 email"
                                      " (0 known hits accepted) (scan file: ")


@pytest.mark.parametrize("table", [None, {}], ids=["no-guard-table", "no-baseline-file"])
def test_no_baseline_file_gives_todays_text(two, table):
    cfg, _, work, _ = two
    if table is not None:
        cfg["guard"] = table
    assert stop(cfg, work) == ("Before the builder step, the secret guard found 2 hits: a.txt:1 email;"
                               f" b.txt:1 user-path (scan file: {item_file(cfg, 'guard.txt')}).")
    assert "NOTE:" not in item_file(cfg, "guard.err").read_text(encoding="utf-8")


def test_an_ignored_file_and_a_commit_are_accepted_by_their_path(item):
    cfg, _, work, file = item
    (work / ".gitignore").write_text("ign/\n", encoding="utf-8")
    (work / "c.txt").write_text("z HITB three\n", encoding="utf-8")
    git(work, "add", ".gitignore", "c.txt")
    git(work, "commit", "-q", "-m", "add c")
    (work / "ign").mkdir()
    (work / "ign" / "x.txt").write_text("q HITA four\n", encoding="utf-8")
    use(cfg, file, f"email ignored ign/x.txt {sha('q HITA four')}", f"user-path tracked c.txt {sha('z HITB three')}")
    assert stop(cfg, work) is None  # c.txt:1 of the diff and a commit, c.txt:1 of the patch
    assert item_file(cfg, "guard.err").read_text(encoding="utf-8").endswith("NOTE: 3 known hits accepted by the baseline\n")


def test_a_baseline_file_with_crlf_line_ends_matches(two):
    cfg, _, work, file = two
    file.write_bytes(f"email tracked a.txt {sha('x HITA one')}\r\nuser-path tracked b.txt {sha('y HITB two')}\r\n".encode())
    cfg["guard"] = {"baseline_file": str(file)}
    assert stop(cfg, work) is None


@pytest.mark.skipif(os.name == "nt", reason="a tab in a file name needs POSIX")
def test_a_path_with_a_control_character_is_never_accepted_and_has_no_entry(item, capsys):
    """Its entry would not be 1 line of the file in general (a newline): no such path is accepted."""
    cfg, personas, work, file = item
    (work / ".gitignore").write_text("ign/\n", encoding="utf-8")
    git(work, "add", ".gitignore")
    git(work, "commit", "-q", "-m", "ignore")
    (work / "ign").mkdir()
    (work / "ign" / "a\tb.txt").write_text("q HITA four\n", encoding="utf-8")
    use(cfg, file, f"email ignored ign/a\tb.txt {sha('q HITA four')}")
    assert "found 1 hits: an ignored file, ign/a\tb.txt:1 email (0 known hits accepted)" in stop(cfg, work)
    capsys.readouterr()
    assert cli.main(["guard-baseline", "7"], cfg=cfg, personas=personas) == 0
    assert capsys.readouterr().out == ""


def test_a_path_with_a_space_is_accepted_by_its_path(item):
    """git ends the +++ line of such a name with a TAB, which is no part of the path."""
    cfg, _, work, file = item
    (work / "a b.txt").write_text("x HITA one\n", encoding="utf-8")
    use(cfg, file, f"email tracked a b.txt {sha('x HITA one')}")
    assert stop(cfg, work) is None


# --- AC 2: the places of rule 2 ---

def _plant(work, how: str) -> list[str]:
    if how == "diff":
        (work / "HITA.txt").write_text("plain\n", encoding="utf-8")
    elif how == "commits":
        (work / "HITA.txt").write_text("plain\n", encoding="utf-8")
        git(work, "add", "HITA.txt")
        git(work, "commit", "-q", "-m", "add a file")
    elif how == "message":
        git(work, "commit", "-q", "--allow-empty", "-m", "HITA")
    elif how == "past-the-end":
        (work / "a.txt").write_text("HITZ\n", encoding="utf-8")
    return ["HITA in the title"] if how == "pr" else []


@pytest.mark.parametrize("how, place", [
    ("diff", "of the diff"), ("commits", "a commit, line"), ("message", "a commit message"),
    ("pr", "the pull request title or body"), ("past-the-end", "line 1000"),
])
def test_places_without_a_path_are_never_accepted(item, how, place):
    """Each entry has the class, either kind, the hash of the scan line and the place itself as the path."""
    cfg, _, work, file = item
    extra = _plant(work, how)
    first = stop(cfg, work, extra)
    assert place in first and "(scan file: " in first
    lines = item_file(cfg, "guard.txt").read_bytes().split(b"\n")
    hits = [json.loads(h) for h in item_file(cfg, "guard.hits").read_text(encoding="utf-8").splitlines()]
    entries = [f"{h['class']} {kind} {h['place']} {hashlib.sha256(lines[h['line'] - 1] if h['line'] <= len(lines) else b'').hexdigest()}"
               for h in hits for kind in ("ignored", "tracked")]
    use(cfg, file, *entries)
    second = stop(cfg, work, extra)
    assert second == first.replace(" (scan file: ", " (0 known hits accepted) (scan file: ")


# --- AC 3: the file and the helper ---

@pytest.mark.parametrize("line, why", [
    ("email tracked a.txt", "not <class> <kind> <path> <sha256>"),
    ("email tracked " + "a" * 64, "not <class> <kind> <path> <sha256>"),
    ("email a.txt " + "a" * 64, "not <class> <kind> <path> <sha256>"),  # a line with no kind
    ("email diff a.txt " + "a" * 64, "the kind is not ignored or tracked"),
    ("email tracked a.txt " + "A" * 64, "the hash is not 64 lower case hex characters"),
    ("email tracked a.txt " + "a" * 63, "the hash is not 64 lower case hex characters"),
])
def test_a_bad_line_waits_with_its_number(two, line, why):
    cfg, personas, work, file = two
    use(cfg, file, f"email tracked a.txt {sha('x HITA one')}", line)
    text = f"the secret guard did not run: {file}: line 4: {why}"
    assert stop(cfg, work) == f"Before the builder step, {text}."
    assert cli.main(["guard-baseline", "7"], cfg=cfg, personas=personas) == 2


def test_a_baseline_with_only_comments_is_valid_and_accepts_nothing(two):
    cfg, _, work, file = two
    use(cfg, file)
    assert "found 2 hits: a.txt:1 email; b.txt:1 user-path (0 known hits accepted)" in stop(cfg, work)


@pytest.mark.parametrize("where", ["relative", "missing", "clone", "work-home", "state-home", "link", "not-a-string"])
def test_a_bad_path_waits_and_the_helper_exits_2(two, where, tmp_path, capsys):
    cfg, personas, work, file = two
    file.write_text(f"email tracked a.txt {sha('x HITA one')}\n", encoding="utf-8")
    link = tmp_path / "owner" / "link.txt"
    inside = Path(cfg["state"]["home"]) / "baseline.txt"
    inside.write_text(file.read_text(encoding="utf-8"), encoding="utf-8")
    value = {"relative": "baseline.txt", "missing": str(tmp_path / "owner" / "none.txt"),
             "clone": str(ROOT / "baseline.txt"), "work-home": str(Path(cfg["work"]["home"]) / "baseline.txt"),
             "state-home": str(inside), "link": str(link), "not-a-string": 7}[where]
    if where == "link":
        link.symlink_to(inside)
    cfg["guard"] = {"baseline_file": value}
    text = stop(cfg, work)
    assert text.startswith(f"Before the builder step, the secret guard did not run: {value}: ")
    capsys.readouterr()
    assert cli.main(["guard-baseline", "7"], cfg=cfg, personas=personas) == 2
    assert capsys.readouterr().err == f"wb: {text[len('Before the builder step, '):-1]}\n"


@pytest.mark.parametrize("where", ["clone", "work-home", "state-home"])
def test_a_real_file_inside_a_refused_folder_waits_with_the_path_rule(two, where, tmp_path, monkeypatch, capsys):
    """A readable file with a valid entry: only the path rule can refuse it."""
    cfg, personas, work, file = two
    clone = tmp_path / "clone"
    clone.mkdir()
    monkeypatch.setattr("wb.baseline.ROOT", clone)
    top, name = {"clone": (clone, "the code clone"), "work-home": (Path(cfg["work"]["home"]), "work.home"),
                 "state-home": (Path(cfg["state"]["home"]), "state.home")}[where]
    inside = top / "baseline.txt"
    inside.write_text(f"email tracked a.txt {sha('x HITA one')}\n", encoding="utf-8")
    cfg["guard"] = {"baseline_file": str(inside)}
    text = f"the secret guard did not run: {inside}: the path is inside {name}"
    assert stop(cfg, work) == f"Before the builder step, {text}."
    capsys.readouterr()
    assert cli.main(["guard-baseline", "7"], cfg=cfg, personas=personas) == 2
    assert capsys.readouterr().err == f"wb: {text}\n"


@pytest.mark.parametrize("where", ["nul", "loop"])
def test_a_path_that_can_not_be_resolved_waits_and_the_helper_exits_2(two, where, tmp_path, monkeypatch, capsys):
    """A NUL in the path, or a link loop as Python before 3.13 resolves it (RuntimeError): never a crash."""
    cfg, personas, work, _ = two
    loop = tmp_path / "owner" / "loop.txt"
    value = str(tmp_path / "owner" / "a\0b.txt") if where == "nul" else str(loop)
    if where == "loop":
        loop.symlink_to(loop)
        resolve = Path.resolve

        def old_resolve(self, strict=False):
            if self == loop:
                raise RuntimeError(f"Symlink loop from {str(self)!r}")
            return resolve(self, strict)
        monkeypatch.setattr(Path, "resolve", old_resolve)
    cfg["guard"] = {"baseline_file": value}
    text = stop(cfg, work)
    assert text.startswith(f"Before the builder step, the secret guard did not run: {value}: cannot resolve it: ")
    capsys.readouterr()
    assert cli.main(["guard-baseline", "7"], cfg=cfg, personas=personas) == 2
    assert capsys.readouterr().err == f"wb: {text[len('Before the builder step, '):-1]}\n"


@pytest.mark.parametrize("kind", ["ignored", "tracked"])
def test_an_entry_accepts_only_a_hit_of_its_kind(item, kind, capsys):
    """An entry for an ignored file does not accept the same line once it is committed, and the reverse."""
    cfg, personas, work, file = item
    (work / ".gitignore").write_text("ign/\n", encoding="utf-8")
    git(work, "add", ".gitignore")
    git(work, "commit", "-q", "-m", "ignore")
    (work / "ign").mkdir()
    (work / "ign" / "x.txt").write_text("q HITA four\n", encoding="utf-8")
    use(cfg, file, f"email {kind} ign/x.txt {sha('q HITA four')}")
    ignored = stop(cfg, work)
    if kind == "tracked":  # the helper gives the kind of the hit
        capsys.readouterr()
        assert cli.main(["guard-baseline", "7"], cfg=cfg, personas=personas) == 0
        assert capsys.readouterr().out == f"email ignored ign/x.txt {sha('q HITA four')}\n"
    git(work, "add", "-f", "ign/x.txt")
    git(work, "commit", "-q", "-m", "add x")
    committed = stop(cfg, work)
    if kind == "ignored":
        assert ignored is None
        assert committed.startswith("Before the builder step, the secret guard found 2 hits: ign/x.txt:1 email;"
                                    " a commit, ign/x.txt:1 email (0 known hits accepted) (scan file: ")
    else:
        assert ignored.startswith("Before the builder step, the secret guard found 1 hits: an ignored file,"
                                  " ign/x.txt:1 email (0 known hits accepted) (scan file: ")
        assert committed is None


@pytest.mark.parametrize("prefix", ["an ignored file, ", "a commit, "])
def test_a_file_named_with_a_display_prefix_keeps_its_own_kind_and_path(item, prefix, capsys):
    """The kind and the path come from the source of the hit, never from its display text: a file in the diff
    whose name starts with a prefix of the places is of kind tracked, at its whole name."""
    cfg, personas, work, file = item
    name = prefix + "x.txt"
    (work / name).write_text("x HITA one\n", encoding="utf-8")
    use(cfg, file, f"email ignored x.txt {sha('x HITA one')}", f"email tracked x.txt {sha('x HITA one')}",
        f"email ignored {name} {sha('x HITA one')}")
    assert stop(cfg, work).startswith(f"Before the builder step, the secret guard found 1 hits: {name}:1 email"
                                      " (0 known hits accepted) (scan file: ")
    hits = [json.loads(h) for h in item_file(cfg, "guard.hits").read_text(encoding="utf-8").splitlines()]
    assert [(h["place"], h["kind"], h["path"]) for h in hits] == [(f"{name}:1", "tracked", name)]
    capsys.readouterr()
    assert cli.main(["guard-baseline", "7"], cfg=cfg, personas=personas) == 0
    out = capsys.readouterr().out
    assert out == f"email tracked {name} {sha('x HITA one')}\n"
    file.write_text(out, encoding="utf-8")
    assert stop(cfg, work) is None  # its own entry accepts it


@pytest.mark.parametrize("line", [" x HITA one", "x HITA one ", "x HITA one\t"], ids=["leading", "trailing", "tab"])
def test_a_line_with_1_more_space_is_a_new_hit(item, line):
    """The hash is of the exact bytes of the scan line: a whitespace variant of an accepted line waits."""
    cfg, _, work, file = item
    (work / "a.txt").write_text(line + "\n", encoding="utf-8")
    use(cfg, file, f"email tracked a.txt {sha('x HITA one')}")
    assert stop(cfg, work).startswith("Before the builder step, the secret guard found 1 hits: a.txt:1 email"
                                      " (0 known hits accepted) (scan file: ")


def test_a_relative_path_to_a_real_file_waits_with_the_path_rule(two, tmp_path, monkeypatch, capsys):
    """A readable file with a valid entry, named from the cwd: only the rule of an absolute path can refuse it."""
    cfg, personas, work, file = two
    use(cfg, file, f"email tracked a.txt {sha('x HITA one')}", f"user-path tracked b.txt {sha('y HITB two')}")
    monkeypatch.chdir(file.parent)
    assert Path(file.name).read_text(encoding="utf-8")  # readable from the cwd
    cfg["guard"] = {"baseline_file": file.name}
    text = f"the secret guard did not run: {file.name}: the path is not absolute"
    assert stop(cfg, work) == f"Before the builder step, {text}."
    capsys.readouterr()
    assert cli.main(["guard-baseline", "7"], cfg=cfg, personas=personas) == 2
    assert capsys.readouterr().err == f"wb: {text}\n"


def test_a_bad_baseline_waits_also_when_the_scan_is_clean(item):
    cfg, _, work, file = item
    use(cfg, file, "email a.txt")
    assert stop(cfg, work) == f"Before the builder step, the secret guard did not run: {file}: line 3: not <class> <kind> <path> <sha256>."


def test_guard_baseline_prints_sorted_unique_entries_that_make_the_scan_clean(item, capsys):
    cfg, personas, work, file = item
    (work / "b.txt").write_text("y HITB two\ny HITB two\n", encoding="utf-8")  # 2 hits, 1 entry
    (work / "a.txt").write_text("x HITA one\n", encoding="utf-8")
    git(work, "commit", "-q", "--allow-empty", "-m", "HITA")  # a commit message: no entry
    assert stop(cfg, work).startswith("Before the builder step, the secret guard found 4 hits: ")
    capsys.readouterr()
    assert cli.main(["guard-baseline", "7"], cfg=cfg, personas=personas) == 0
    out = capsys.readouterr().out
    assert out == f"email tracked a.txt {sha('x HITA one')}\nuser-path tracked b.txt {sha('y HITB two')}\n"
    file.write_text(out, encoding="utf-8")
    cfg["guard"] = {"baseline_file": str(file)}
    assert stop(cfg, work) == ("Before the builder step, the secret guard found 1 hits: a commit message email"
                               f" (3 known hits accepted) (scan file: {item_file(cfg, 'guard.txt')}).")


def test_guard_baseline_prints_no_line_text(item, capsys):
    cfg, personas, work, _ = item
    text = "pass" + "word = " + "HITA" + "-s3" + "cr3t"
    (work / "a.txt").write_text(text + "\n", encoding="utf-8")
    assert stop(cfg, work) is not None
    capsys.readouterr()
    assert cli.main(["guard-baseline", "7"], cfg=cfg, personas=personas) == 0
    out = capsys.readouterr().out
    assert out == f"email tracked a.txt {sha(text)}\n"
    assert all(text not in line and "s3cr3t" not in line for line in out.splitlines())


def test_guard_baseline_with_no_wait_exits_2(item, capsys):
    cfg, personas, work, _ = item
    for item_id in ("7", "99"):  # no scan yet; an unknown item
        assert cli.main(["guard-baseline", item_id], cfg=cfg, personas=personas) == 2
        assert capsys.readouterr().err == "wb: no guard wait to read\n"
    (work / "a.txt").write_text("x HITA one\n", encoding="utf-8")
    assert stop(cfg, work) is not None and item_file(cfg, "guard.hits").exists()
    (work / "a.txt").unlink()
    assert stop(cfg, work) is None  # a clean scan deletes guard.hits
    assert not item_file(cfg, "guard.hits").exists()
    assert cli.main(["guard-baseline", "7"], cfg=cfg, personas=personas) == 2
    assert capsys.readouterr().err == "wb: no guard wait to read\n"


def test_a_scan_that_fails_after_the_scan_file_leaves_no_old_hits(item, tmp_path, monkeypatch):
    cfg, _, work, _ = item
    (work / "a.txt").write_text("x HITA one\n", encoding="utf-8")
    assert stop(cfg, work) is not None and item_file(cfg, "guard.hits").exists()
    (tmp_path / "fake-root" / "scripts" / "secret-scan.sh").write_text("exit 3\n", encoding="utf-8")
    assert "the secret scan exited with code 3" in stop(cfg, work)
    assert not item_file(cfg, "guard.hits").exists()


def test_review_pr_passes_no_baseline():
    """Only guard_stop passes the baseline: a hit that the owner accepted says nothing about another user's PR."""
    text = (ROOT / "wb" / "review_pr.py").read_text(encoding="utf-8")
    assert "baseline" not in text


# --- AC 4: docs ---

def test_readme_states_the_baseline():
    readme = (ROOT / "wb" / "README.md").read_text(encoding="utf-8")
    section = readme.split("\n## The secret guard\n", 1)[1].split("\n## ", 1)[0]
    for pin in ("`guard.baseline_file`", "`<class> <kind> <path> <sha256>`", "`ignored`", "`tracked`", "python -m wb guard-baseline <id>",
                "a new entry needs the owner's approval", "a commit message", "the pull request title or body",
                "known hits accepted", "`guard.hits`", "fails closed"):
        assert pin in section, pin
    assert "python -m wb guard-baseline <id>\n" in readme.split("\n## Commands\n", 1)[1].split("\n## ", 1)[0]
    assert "| `guard-baseline` |" in readme
    assert "`guard.hits`" in readme.split("\n## The item folder\n", 1)[1].split("\n## ", 1)[0]
    assert "`guard.baseline_file`" in readme.split("\n## Config\n", 1)[1].split("\n## ", 1)[0]


def test_example_config_has_the_commented_guard_table():
    path = ROOT / "config" / "workbench.example.toml"
    text = path.read_text(encoding="utf-8")
    assert "\n# [guard]\n" in text and "\n# baseline_file = " in text
    with path.open("rb") as f:
        assert "guard" not in tomllib.load(f)  # the default stays none
