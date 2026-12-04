"""scripts/public_export.py: the public tree of 1 commit, its rules, scans, tests and release note.

Each test builds a fixture git repo in tmp_path with invented values, points the script's ROOT at it and
runs main() in the process. A value that the scan must find is built at run time from pieces.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from conftest import ROOT

SPEC = importlib.util.spec_from_file_location("public_export", ROOT / "scripts" / "public_export.py")
pe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pe)

TICKET = "TICK" + "-" + "77"  # the invented ref form of the fixture scan
CONFIG = (ROOT / "tests" / "fixtures" / "public_export" / "public.toml").read_text(encoding="utf-8")
FILES = {
    "README.md": "# Fixture\n\nA fixture repo.\n",
    "pyproject.toml": '[project]\nname = "fixture"\nversion = "0.0.1"\n',
    "src/app.py": "VALUE = 1\n",
    "src/deep/inner.py": "VALUE = 2\n",
}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


def make_repo(tmp_path: Path, files: dict[str, str] | None = None) -> Path:
    """A git repo with the files and the secret scan of this repo, 1 commit."""
    repo = tmp_path / "repo"
    for path, text in {**FILES, **(files or {})}.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8")
    (repo / "scripts").mkdir(exist_ok=True)
    for name in ("secret-scan.sh", "patterns.txt", "known-message-hits.txt"):
        shutil.copy2(ROOT / "scripts" / name, repo / "scripts" / name)
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "-q", "-m", "fixture")
    return repo


class Env:
    def __init__(self, tmp_path, monkeypatch, capsys, files=None, config=CONFIG, private=""):
        self.tmp, self.capsys = tmp_path, capsys
        self.repo = make_repo(tmp_path, files)
        self.temp = tmp_path / "temp"  # the temp folders of the script: empty after each run
        self.temp.mkdir()
        monkeypatch.setattr(pe, "ROOT", self.repo)
        monkeypatch.setattr(tempfile, "tempdir", str(self.temp))
        monkeypatch.delenv("WORKBENCH_DENYLIST", raising=False)
        self.config = tmp_path / "public.toml"
        self.config.write_text(config, encoding="utf-8")
        self.private = tmp_path / "private.toml"
        self.private.write_text(private, encoding="utf-8")
        self.private.chmod(0o600)
        self.out = tmp_path / "out"
        self.note = tmp_path / "out.release.md"

    def run(self, *extra: str, out: Path | None = None, version: str = "1.2.3", commit: str = "HEAD"):
        args = [f"--commit={commit}", "--out", str(out or self.out), "--version", version,
                "--config", str(self.config), "--private", str(self.private), *extra]
        code = pe.main(args)
        captured = self.capsys.readouterr()
        assert not any(self.temp.iterdir()), "the temp folder is not empty"
        return code, captured.out, captured.err

    def files(self, folder: Path | None = None) -> dict[str, str]:
        folder = folder or self.out
        return {p.relative_to(folder).as_posix(): p.read_text(encoding="utf-8")
                for p in sorted(folder.rglob("*")) if p.is_file()}


@pytest.fixture
def env(tmp_path, monkeypatch, capsys):
    return lambda **kw: Env(tmp_path, monkeypatch, capsys, **kw)


# --- AC 1: the command ---------------------------------------------------------------------------------------

def test_export_reads_the_commit_not_the_work_tree(env):
    e = env()
    (e.repo / "src" / "app.py").write_text("VALUE = 'not committed'\n", encoding="utf-8")
    (e.repo / "untracked.txt").write_text("new\n", encoding="utf-8")
    code, out, err = e.run()
    assert (code, err) == (0, "")
    files = e.files()
    assert files["src/app.py"] == "VALUE = 1\n"
    assert "untracked.txt" not in files and not any(p.startswith(".git") for p in files)
    assert out == f"EXPORT OK: {e.out} - note {e.note}\n"


def test_export_keeps_the_execute_bit(env):
    e = env(files={"tool.sh": "#!/bin/sh\necho ok\n"})
    os.chmod(e.repo / "tool.sh", 0o755)
    git(e.repo, "-c", "core.fileMode=true", "add", "tool.sh")
    git(e.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "-q", "-m", "mode")
    assert e.run()[0] == 0
    if os.name == "posix":
        assert os.stat(e.out / "tool.sh").st_mode & 0o100
        assert not os.stat(e.out / "README.md").st_mode & 0o111


@pytest.mark.parametrize("kind", ["missing", "empty", "trailing slash"])
def test_out_missing_or_empty_is_written(env, kind):
    e = env()
    if kind != "missing":
        e.out.mkdir()
    code, out, _ = e.run(out=Path(f"{e.out}/") if kind == "trailing slash" else None)
    assert code == 0 and (e.out / "README.md").is_file() and e.note.is_file()


@pytest.mark.parametrize("kind", ["a file in it", "a file"])
def test_out_not_empty_is_exit_1_and_no_write(env, kind):
    e = env()
    if kind == "a file":
        e.out.write_text("x", encoding="utf-8")
    else:
        e.out.mkdir()
        (e.out / "old.txt").write_text("x", encoding="utf-8")
    code, out, err = e.run()
    assert code == 1 and out == ""
    assert err.startswith("EXPORT ERROR: --out is not") and err.count("\n") == 1
    assert not e.note.exists()
    assert (e.out.read_text() == "x") if kind == "a file" else [p.name for p in e.out.iterdir()] == ["old.txt"]


def test_default_private_file_comes_from_the_config(env, tmp_path):
    e = env()
    e.config.write_text(f'[export]\nprivate_file = "{(tmp_path / "nowhere.toml").as_posix()}"\n' + CONFIG,
                        encoding="utf-8")
    code = pe.main(["--commit", "HEAD", "--out", str(e.out), "--version", "1.0.0", "--config", str(e.config)])
    err = e.capsys.readouterr().err
    assert code == 1 and err == f"EXPORT ERROR: private file not found: {tmp_path / 'nowhere.toml'}\n"


def test_default_config_is_the_one_of_the_repo(env):
    e = env()
    (e.repo / "config").mkdir()
    (e.repo / "config" / "public-export.toml").write_text("[[exclude]]\nglob = 'src'\n" + CONFIG, encoding="utf-8")
    code = pe.main(["--commit", "HEAD", "--out", str(e.out), "--version", "1.0.0", "--private", str(e.private)])
    assert code == 0 and "src/app.py" not in e.files()


def test_no_network_command_in_the_code():
    text = (ROOT / "scripts" / "public_export.py").read_text(encoding="utf-8")
    assert "push" not in text.lower()
    for word in (r"\bgh\b", r"\burllib\b", r"\bsocket\b", r"http\.client", r"\brequests\b", r"\bcurl\b"):
        assert not re.search(word, text), word


# --- AC 2: the rule kinds and their order ---------------------------------------------------------------------

def test_exclude_a_file_and_a_folder_and_a_star_stays_in_1_folder(env):
    e = env(config=CONFIG + "[[exclude]]\nglob = 'src/*.py'\n\n[[exclude]]\nglob = 'docs'\n",
            files={"docs/a.md": "a\n", "docs/b/c.md": "c\n"})
    assert e.run()[0] == 0
    assert sorted(e.files()) == ["README.md", "pyproject.toml", "src/deep/inner.py"]
    note = e.note.read_text(encoding="utf-8")
    assert "- public exclude 2: 1\n- public exclude 3: 2\n" in note


def test_double_star_crosses_folders(env):
    e = env(config=CONFIG + "[[exclude]]\nglob = 'src/**/*.py'\n")
    assert e.run()[0] == 0
    assert sorted(e.files()) == ["README.md", "pyproject.toml"]


@pytest.mark.parametrize("keep, want", [("", "# head 1\n\n# head 2\n"), ("keep_header = false\n", "")])
def test_clear_keeps_the_header_only(env, keep, want):
    e = env(config=CONFIG + f"[[clear]]\nglob = 'list.txt'\n{keep}",
            files={"list.txt": "# head 1\n\n# head 2\nentry 1\n# not header\n"})
    assert e.run()[0] == 0
    assert e.files()["list.txt"] == want


def test_replace_line_by_line_and_multiline(env):
    config = CONFIG + ("[[replace]]\nglob = 'notes.md'\nregex = 'a\\s+b'\nreplacement = 'X'\n\n"
                       "[[replace]]\nglob = 'notes.md'\nregex = '^drop\\n'\nreplacement = ''\nmultiline = true\n\n"
                       "[[replace]]\nglob = 'notes.md'\nregex = '(\\w+)@@'\nreplacement = '\\1!'\n")
    e = env(config=config, files={"notes.md": "a b\na\nb\ndrop\nkeep@@\n"})
    assert e.run()[0] == 0
    assert e.files()["notes.md"] == "X\na\nb\nkeep!\n"  # line by line: a\nb is not 1 match
    note = e.note.read_text(encoding="utf-8")
    assert "- public replace 1: 1\n- public replace 2: 1\n- public replace 3: 1\n" in note


def test_version_field(env):
    e = env()
    assert e.run(version="4.5.6")[0] == 0
    assert 'version = "4.5.6"' in e.files()["pyproject.toml"]
    assert "- public version 1: 1" in e.note.read_text(encoding="utf-8")


def test_order_of_the_kinds_and_public_before_private(env):
    config = CONFIG.replace("^version = \"[^\"]*\"", "^version = \"mid\"") + (
        "[[replace]]\nglob = '**'\nregex = 'alpha'\nreplacement = 'beta'\n\n"
        "[[replace]]\nglob = 'pyproject.toml'\nregex = 'version = \"0.0.1\"'\nreplacement = 'version = \"mid\"'\n\n"
        "[[clear]]\nglob = 'list.txt'\n\n"
        "[[exclude]]\nglob = 'gone.txt'\n")
    private = ("[[replace]]\nglob = '**'\nregex = 'beta'\nreplacement = 'gamma'\n\n"
               "[[exclude]]\nglob = 'gone.txt'\n")
    e = env(config=config, private=private,
            files={"text.md": "alpha\n", "list.txt": "# h\nalpha\n", "gone.txt": "alpha\n"})
    assert e.run(version="2.0.0")[0] == 0
    files = e.files()
    assert files["text.md"] == "gamma\n"  # the private replace ran after the public one
    assert files["list.txt"] == "# h\n"  # clear before replace: the replace saw no alpha here
    assert 'version = "2.0.0"' in files["pyproject.toml"]  # replace before version
    note = e.note.read_text(encoding="utf-8")
    assert "- public replace 1: 1\n" in note  # text.md only: gone.txt was excluded first, list.txt cleared
    assert "- private exclude 1: 0\n" in note  # the public exclude came first
    assert "## Rules with no match\n\n- private exclude 1\n\n" in note


@pytest.mark.parametrize("config, what", [
    ("[[replace]]\nglob = '**'\nregex = 'SECRET-WORD('\nreplacement = ''\n", " replace rule 1: bad regex"),
    ("[[exclude]]\nglob = 'a'\nhidden = 'SECRET-WORD'\n", " exclude rule 2: unknown key hidden"),
    ("[[clear]]\nglob = 'a'\nkeep_header = 'SECRET-WORD'\n", " clear rule 1: keep_header must be of type bool"),
    ("[[replace]]\nglob = '**'\nregex = 'a'\nreplacement = '\\9'\n", " replace rule 1: bad replacement"),
    ("[[scan]]\nclass = 'x'\nregex = '[SECRET-WORD'\n", " scan rule 2: bad regex"),
    ("[export]\nwhat = 1\n", " export: unknown key what"),
    ("[export]\ntest_seconds = 'SECRET-WORD'\n", " export.test_seconds: must be of type int"),
    ("[texts]\ndone = 'SECRET-WORD {nope}'\n", " texts.done: a placeholder other than out, note"),
    ("[other]\n", ": unknown table other"),
])
def test_bad_rule_names_the_file_and_rule_never_the_value(env, config, what):
    e = env(config=CONFIG + config, files={"a": "a\n"})
    code, out, err = e.run()
    assert code == 1 and out == "" and not e.out.exists() and not e.note.exists()
    assert err == f"EXPORT ERROR: {e.config}{what}\n"
    assert "SECRET-WORD" not in err


@pytest.mark.parametrize("rule, what", [
    ("[[replace]]\nglob = 'nothing/**'\nregex = 'SECRET-WORD'\nreplacement = '\\9'\n", "replace rule 1"),
    ("[[replace]]\nglob = 'nothing/**'\nregex = '(?P<a>SECRET-WORD)'\nreplacement = '\\g<b>'\n", "replace rule 1"),
    ("[[replace]]\nglob = 'nothing/**'\nregex = 'SECRET-WORD'\nreplacement = '\\q'\n", "replace rule 1"),
    ("[[version]]\nfile = 'missing.toml'\nregex = 'SECRET-WORD'\nreplacement = '{version} \\2'\n", "version rule 2"),
])
def test_bad_replacement_is_found_at_load_when_the_glob_selects_no_file(env, rule, what):
    e = env(config=CONFIG + rule)
    code, out, err = e.run()
    assert code == 1 and out == "" and not e.out.exists() and not e.note.exists()
    assert err == f"EXPORT ERROR: {e.config} {what}: bad replacement\n"


def test_bad_private_replacement_is_found_at_load(env):
    e = env(private="[[replace]]\nglob = 'nothing/**'\nregex = 'SECRET-WORD'\nreplacement = '\\3'\n")
    code, _, err = e.run()
    assert code == 1 and err == f"EXPORT ERROR: {e.private} replace rule 1: bad replacement\n"


def test_bad_private_rule_names_the_private_file(env):
    e = env(private="[[replace]]\nglob = '**'\nregex = '(SECRET-WORD'\nreplacement = ''\n")
    code, _, err = e.run()
    assert code == 1 and err == f"EXPORT ERROR: {e.private} replace rule 1: bad regex\n"


def test_private_file_has_no_clear_rule(env):
    e = env(private="[[clear]]\nglob = 'a'\n")
    code, _, err = e.run()
    assert code == 1 and err == f"EXPORT ERROR: {e.private}: unknown table clear\n"


def test_rule_with_no_match_is_a_note_line_not_a_stop(env):
    e = env(config=CONFIG + "[[replace]]\nglob = 'nothing/**'\nregex = 'x'\nreplacement = 'y'\n")
    assert e.run()[0] == 0
    assert "## Rules with no match\n\n- public replace 1\n\n" in e.note.read_text(encoding="utf-8")


# --- AC 3: the shipped config and the example private file ------------------------------------------------------

def test_shipped_config_and_example_private_file_load(tmp_path):
    export, texts, rules, scans = pe.load_config(ROOT / "config" / "public-export.toml")
    assert export == pe.EXPORT and texts == pe.TEXTS
    assert {r["kind"] for r in rules} == {"exclude", "clear", "replace", "version"}
    assert {s["class"] for s in scans} >= {"tracker-ref", "ruling-ref", "private-ip"}
    copy = tmp_path / "private.toml"
    shutil.copy(ROOT / "config" / "public-private.example.toml", copy)
    copy.chmod(0o600)
    names, private = pe.load_private(copy)
    assert names and {r["kind"] for r in private} == {"exclude", "replace"}


@pytest.fixture(scope="module")
def shipped(tmp_path_factory) -> dict[str, list]:
    """The shipped rules and the example private file applied to the tracked files of the work tree."""
    tmp = tmp_path_factory.mktemp("shipped")
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    files = {}
    for name in filter(None, listed.decode("utf-8").split("\0")):
        path = ROOT / name
        if path.is_file() and not path.is_symlink():
            data = path.read_bytes()
            try:
                data = data.decode("utf-8")
            except UnicodeDecodeError:
                pass
            files[name] = [data, 0o755 if os.access(path, os.X_OK) else 0o644]
    _, _, rules, _ = pe.load_config(ROOT / "config" / "public-export.toml")
    private = tmp / "private.toml"
    shutil.copy(ROOT / "config" / "public-private.example.toml", private)
    private.chmod(0o600)
    pe.apply(files, rules + pe.load_private(private)[1], "0.0.0")
    return files


def test_shipped_config_excludes_no_test(shipped):
    listed = subprocess.run(["git", "ls-files", "tests"], cwd=ROOT, capture_output=True, text=True, check=True)
    tests = [p for p in listed.stdout.splitlines() if re.fullmatch(r"tests/(?:.*/)?test_[^/]*\.py", p)]
    assert tests and [p for p in tests if p not in shipped] == []


def pins(text: str) -> tuple:
    return ast.literal_eval(re.search(r"for pin in (\(.*?\)):", text).group(1))


def test_shipped_config_keeps_every_pin_of_the_spec_checks_test(shipped):
    main = pins((ROOT / "tests" / "test_wb_spec_checks.py").read_text(encoding="utf-8"))
    public = pins(shipped["tests/test_wb_spec_checks.py"][0])
    assert len(public) == len(main) == 7
    doc = ast.get_docstring(ast.parse(shipped["wb/spec_checks.py"][0]))
    assert [p for p in public if p not in doc] == []


def test_the_reference_tests_pass_in_the_public_copy(shipped, tmp_path):
    """The public copy ships no reference item: its reference tests loop over the folders that exist."""
    assert not [p for p in shipped if re.match(r"reference/[^/]+/", p)]
    pe.write(shipped, tmp_path / "x")
    modules = ["tests/test_reference_items.py", "tests/test_runner_reference.py", "tests/test_wb_spec_checks.py"]
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *modules], cwd=tmp_path / "x",
                       capture_output=True, text=True, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
    assert " passed" in r.stdout and " failed" not in r.stdout and " error" not in r.stdout


def test_shipped_scan_rows_find_each_form():
    _, _, _, scans = pe.load_config(ROOT / "config" / "public-export.toml")
    forms = {"tracker-ref": ["AD" + "O #" + "12", "AD" + "O item #" + "3, AC 1: x", "x it" + "em #" + "4 y", "(" + "#5)"],
             "ruling-ref": ["Q" + "12 A: x", "(" + "Q" + "7 A)"],
             "private-ip": ["1" + "0.1.2.3", "17" + "2.20.0.1", "19" + "2.168.1.1"]}
    for cls, values in forms.items():
        for value in values:
            assert any(s["re"].search(value) for s in scans if s["class"] == cls), value
    assert not any(s["re"].search("17" + "2.32.0.1 or 1" + "00.0.0.1 or 19" + "2.169.0.1") for s in scans)


@pytest.mark.parametrize("address", ["1" + "0.1.2.3", "17" + "2.16.0.1", "19" + "2.168.1.1"])
@pytest.mark.parametrize("before, after", [("The host is ", "."), ("at ", ", then"), ("(", ")"), ("[", "]"),
                                            ('"', '"'), ("'", "'"), ("ends with ", ""), ("", ".\nnext")])
def test_shipped_private_ip_rows_find_an_address_that_ends_a_sentence(address, before, after):
    _, _, _, scans = pe.load_config(ROOT / "config" / "public-export.toml")
    rows = [s for s in scans if s["class"] == "private-ip"]
    assert any(s["re"].search(before + address + after) for s in rows)


@pytest.mark.parametrize("text", ["17" + "2.15.0.1.", "17" + "2.32.0.1.", "17" + "2.15.0.1", "17" + "2.32.0.1",
                                  "1" + "0.1.2.3.4", "1" + "0.1.2.3.4.", "v1." + "1" + "0.1.2.3", "19" + "2.168.1.1.5",
                                  "1" + "0.1.2.34" + "56", "version 1" + "0.1.2.3.0 here."])
def test_shipped_private_ip_rows_miss_a_near_miss_and_a_longer_number(text):
    _, _, _, scans = pe.load_config(ROOT / "config" / "public-export.toml")
    assert not any(s["re"].search(text) for s in scans if s["class"] == "private-ip")


# --- AC 4 and AC 9: the scans -------------------------------------------------------------------------------------

def test_scan_hit_in_a_text_and_a_path_is_exit_2_with_no_text(env):
    e = env(files={"docs/a.md": f"line 1\nsee {TICKET} here\n", f"notes/{TICKET}.md": "plain\n"})
    code, out, err = e.run()
    assert code == 2
    # the path of a hit shows each matched span as <redacted>: the regex TICK-\d matches all but the last digit
    assert out == (f"SCAN HIT docs/a.md:2 ticket\nSCAN HIT notes/<redacted>{TICKET[-1]}.md:0 ticket\n"
                   "SCAN HIT out.release.md:11 ticket\nEXPORT STOP: 3 scan hits\n")  # the note lists the path
    assert "see" not in out + err and TICKET[:-1] not in out + err
    assert not e.note.exists() and not e.out.exists()


def test_scan_hit_path_escapes_control_characters(env):
    bad = f"ctl\x1b[31m{TICKET}\t.md"
    e = env(files={bad: "plain\n"})
    code, out, err = e.run()
    assert code == 2
    assert out == (f"SCAN HIT ctl\\x1b[31m<redacted>{TICKET[-1]}\\t.md:0 ticket\nSCAN HIT out.release.md:10 ticket\n"
                   "EXPORT STOP: 2 scan hits\n")
    assert "\x1b" not in out + err and TICKET[:-1] not in out + err


def test_every_path_of_a_hit_is_redacted_even_a_secret_scan_hit(env):
    who = "ab" + "@" + "corp" + ".com"
    e = env(private='names = ["Frobnitz"]\n', files={"frobnitz/a.md": f"mail {who}\n"})
    code, out, err = e.run()
    assert code == 2
    assert out == ("SCAN HIT <redacted>/a.md:0 private:name:1\nSCAN HIT <redacted>/a.md:1 email\n"
                   "SCAN HIT out.release.md:10 private:name:1\nEXPORT STOP: 3 scan hits\n")
    assert "robnitz" not in (out + err).lower() and who not in out + err


def test_secret_scan_hit_and_denylist_go_through(env, tmp_path, monkeypatch):
    who = "ab" + "@" + "corp" + ".com"
    e = env(files={"a.md": f"mail {who}\n", "b.md": "the Zorblat team\n"})
    deny = tmp_path / "deny.txt"
    deny.write_text("org zorblat\n", encoding="utf-8")
    monkeypatch.setenv("WORKBENCH_DENYLIST", str(deny))
    code, out, err = e.run()
    assert code == 2
    assert out == "SCAN HIT a.md:1 email\nSCAN HIT b.md:1 private:org\nEXPORT STOP: 2 scan hits\n"
    assert who not in out + err and "orblat" not in out + err


def test_a_denylist_word_in_the_path_of_a_secret_scan_hit_is_redacted(env, tmp_path, monkeypatch):
    who = "ab" + "@" + "corp" + ".com"
    word = "Zorb" + "lat"
    e = env(files={f"docs/{word.lower()}/a.md": f"mail {who}\n", f"docs/{word.lower()}_x/c.md": f"mail {who}\n"})
    deny = tmp_path / "deny.txt"
    deny.write_text(f"# a comment\n\n  org \t {word}  \n", encoding="utf-8")
    monkeypatch.setenv("WORKBENCH_DENYLIST", str(deny))
    code, out, err = e.run()
    assert code == 2
    # the path is checked with the rules of secret-scan.sh: a whole word, so a part with the word and a _ is
    # no hit there and shows as it is. The note lists the paths, so secret-scan.sh finds the word there too.
    assert out == ("SCAN HIT MESSAGE:10 private:org\nSCAN HIT docs/<redacted>/a.md:1 email\n"
                   f"SCAN HIT docs/{word.lower()}_x/c.md:1 email\nEXPORT STOP: 3 scan hits\n")
    assert word.lower() not in (out + err).lower().replace(f"{word.lower()}_x", "")


def test_a_denylist_phrase_across_a_slash_redacts_the_whole_path(env, tmp_path, monkeypatch):
    who = "ab" + "@" + "corp" + ".com"
    e = env(files={"home/zorb" + "user/a.md": f"mail {who}\n"})
    deny = tmp_path / "deny.txt"
    deny.write_text("path home/zorb" + "user\n", encoding="utf-8")
    monkeypatch.setenv("WORKBENCH_DENYLIST", str(deny))
    code, out, _ = e.run()
    assert code == 2 and "SCAN HIT <redacted>:1 email\n" in out and "zorb" not in out


def test_a_path_with_a_line_break_keeps_the_flags_of_the_paths_after_it(env, tmp_path, monkeypatch):
    who = "ab" + "@" + "corp" + ".com"
    word = "zorb" + "lat"
    # the own scan hits the path with the line break: it is 2 lines in the list that secret-scan.sh reads
    e = env(files={f"a\n{TICKET}.md": "plain\n", f"{word}/y.md": f"mail {who}\n"})
    deny = tmp_path / "deny.txt"
    deny.write_text(f"org {word}\n", encoding="utf-8")
    monkeypatch.setenv("WORKBENCH_DENYLIST", str(deny))
    code, out, _ = e.run()
    assert code == 2 and "SCAN HIT <redacted>/y.md:1 email\n" in out and word not in out
    assert f"SCAN HIT a\\n<redacted>{TICKET[-1]}.md:0 ticket\n" in out


def test_private_names_are_scanned_case_insensitive(env):
    e = env(private='names = ["Frobnitz Corp"]\n', files={"a.md": "by FROBNITZ corp\n", "frobnitz corp.txt": "x\n"})
    code, out, err = e.run()
    assert code == 2
    assert out == ("SCAN HIT <redacted>.txt:0 private:name:1\nSCAN HIT a.md:1 private:name:1\n"
                   "SCAN HIT out.release.md:11 private:name:1\nEXPORT STOP: 3 scan hits\n")
    assert "robnitz" not in (out + err).lower()


def test_a_path_whose_match_has_no_span_is_redacted_whole(env):
    # casefold finds the name, a case-blind regex does not: the path shows as <redacted> alone
    e = env(private='names = ["Stra\u00dfe"]\n', files={"STRASSE.md": "x\n"})
    code, out, err = e.run()
    assert code == 2
    assert out == ("SCAN HIT <redacted>:0 private:name:1\nSCAN HIT out.release.md:10 private:name:1\n"
                   "EXPORT STOP: 2 scan hits\n")
    assert "strasse" not in (out + err).lower()


def test_scan_reads_a_file_that_is_not_utf_8(env):
    e = env()
    (e.repo / "blob.bin").write_bytes(b"\xff\xfe " + TICKET.encode() + b"\n")
    git(e.repo, "add", "blob.bin")
    git(e.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "-q", "-m", "blob")
    code, out, _ = e.run()
    assert code == 2 and out == "SCAN HIT blob.bin:1 ticket\nEXPORT STOP: 1 scan hits\n"


@pytest.mark.parametrize("kind", ["missing", "empty"])
def test_scan_hit_leaves_out_empty(env, kind):
    e = env(files={"a.md": TICKET + "\n"})
    if kind == "empty":
        e.out.mkdir()
    assert e.run()[0] == 2
    assert (not e.out.exists()) if kind == "missing" else not any(e.out.iterdir())
    assert not e.note.exists()


def test_scan_hit_in_note_leaves_out_empty(env):
    e = env(config=CONFIG + f"[texts]\nnote_commit = 'Main commit {TICKET}'\n")
    code, out, _ = e.run()
    assert code == 2
    assert out == "SCAN HIT out.release.md:3 ticket\nEXPORT STOP: 1 scan hits\n"
    assert not e.out.exists() and not e.note.exists()


def commit(repo: Path, *paths: str, force: bool = False) -> None:
    git(repo, "add", *(["-f"] if force else []), *paths)
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "-q", "-m", "more")


def test_secret_scan_reads_a_tracked_file_that_gitignore_hides(env):
    who = "ab" + "@" + "corp" + ".com"  # only secret-scan.sh finds an email
    e = env(files={".gitignore": "*.log\n"})
    (e.repo / "trace.log").write_text(f"mail {who}\n", encoding="utf-8")
    commit(e.repo, "trace.log", force=True)
    code, out, err = e.run()
    assert code == 2
    assert out == "SCAN HIT trace.log:1 email\nEXPORT STOP: 1 scan hits\n"
    assert who not in out + err and not e.out.exists() and not e.note.exists()


def test_a_committed_private_file_is_exit_1(env):
    e = env()
    copy = e.repo / "conf" / "private.toml"
    copy.parent.mkdir()
    shutil.copy(e.private, copy)
    commit(e.repo, "conf/private.toml")
    copy.chmod(0o600)
    e.private = copy
    assert error_of(e) == "the private file is in the commit: conf/private.toml"


def test_private_file_never_in_the_result(env, tmp_path):
    private = ('names = ["Quuxly"]\n\n[[replace]]\nglob = "**"\nregex = "Wibble"\nreplacement = "neutral"\n\n'
               '[[exclude]]\nglob = "private/**"\n')
    e = env(private=private, files={"a.md": "by Wibble\n", "private/plan.md": "plan\n"})
    shutil.copy(e.private, e.repo / "private.toml")  # even a copy inside the repo work tree stays out
    assert e.run()[0] == 0
    text = "".join(e.files().values()) + e.note.read_text(encoding="utf-8")
    for word in ("Quuxly", "Wibble", "private/", str(e.private)):
        assert word not in text
    assert e.files()["a.md"] == "by neutral\n"


# --- AC 5: tests on the result -------------------------------------------------------------------------------------

PASS = "def test_ok():\n    assert True\n"
FAIL = "def test_bad():\n    assert False\n"


def test_tests_green_is_exit_0_with_counts(env):
    e = env(files={"tests/test_a.py": PASS})
    code, out, _ = e.run("--tests")
    assert code == 0
    assert "## Tests\n\n1 passed, 0 failed\n" in e.note.read_text(encoding="utf-8")


def test_exit_4_keeps_result_no_note(env, tmp_path):
    e = env(files={"tests/test_a.py": PASS + "\n\n" + FAIL})
    code, out, err = e.run("--tests")
    assert code == 4
    assert out == "EXPORT STOP: tests failed - 1 failed, 1 passed\n"
    assert not e.note.exists()
    exported = sorted(e.files())
    other = tmp_path / "other"
    assert e.run(out=other)[0] == 0  # the same fixture with no tests
    assert exported == sorted(e.files(other))  # the built result, not the tested copy


def test_scan_hit_stops_before_the_tests(env, tmp_path):
    flag = tmp_path / "ran"
    e = env(files={"a.md": TICKET + "\n", "tests/test_a.py": f"def test_x():\n    open({str(flag)!r}, 'w').close()\n"})
    assert e.run("--tests")[0] == 2
    assert not flag.exists()


def test_the_final_note_is_scanned_again(env):
    # the test counts are known only after the tests: a hit in their text stops the export after the tests
    e = env(config=CONFIG + f"[texts]\ntests_counts = '{{passed}} passed, {{failed}} failed {TICKET}'\n",
            files={"tests/test_a.py": PASS})
    code, out, err = e.run("--tests")
    assert code == 2 and out == "SCAN HIT out.release.md:30 ticket\nEXPORT STOP: 1 scan hits\n"
    assert not e.out.exists() and not e.note.exists()


def test_scan_hit_in_the_note_stops_before_the_tests(env, tmp_path):
    flag = tmp_path / "ran"
    e = env(files={"tests/test_a.py": f"def test_x():\n    open({str(flag)!r}, 'w').close()\n"})
    last = tmp_path / "last"
    last.mkdir()
    (last / f"{TICKET}.md").write_text("old\n", encoding="utf-8")  # a removed path: new text of the note
    code, out, err = e.run("--last", str(last), "--tests")
    assert code == 2 and out == "SCAN HIT out.release.md:14 ticket\nEXPORT STOP: 1 scan hits\n"
    assert not flag.exists() and not e.out.exists() and not e.note.exists()


# --- AC 6: the release note ------------------------------------------------------------------------------------------

def test_release_note(env, tmp_path):
    e = env(config=CONFIG + "[[replace]]\nglob = 'src/app.py'\nregex = '1'\nreplacement = '9'\n",
            files={"tests/test_a.py": PASS})
    last = tmp_path / "last"
    (last / ".git").mkdir(parents=True)
    (last / ".git" / "config").write_text("x", encoding="utf-8")
    (last / "README.md").write_text(FILES["README.md"], encoding="utf-8")
    (last / "src").mkdir()
    (last / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (last / "old.md").write_text("old\n", encoding="utf-8")
    assert e.run("--last", str(last), "--tests")[0] == 0
    sha = git(e.repo, "rev-parse", "HEAD")
    assert e.note.read_text(encoding="utf-8") == f"""# Release 1.2.3

## Main commit

{sha}

## Files against the last release

- added: `pyproject.toml`
- added: `src/deep/inner.py`
- added: `tests/test_a.py`
- changed: `src/app.py`
- removed: `old.md`

## Rules

- public exclude 1: 3
- public replace 1: 1
- public version 1: 1

## Rules with no match

- none

## Scan

no hit

## Tests

1 passed, 0 failed
"""


def test_release_note_texts_come_from_the_config(env):
    texts = ("[texts]\nnote_title = 'Version {version}'\nnote_tests = 'Checks'\ntests_not_run = 'skipped'\n"
             "done = 'DONE {out}'\n")
    e = env(config=CONFIG + texts)
    code, out, _ = e.run()
    assert code == 0 and out == f"DONE {e.out}\n"
    note = e.note.read_text(encoding="utf-8")
    assert note.startswith("# Version 1.2.3\n") and note.endswith("## Checks\n\nskipped\n")


def test_note_option_writes_there_and_never_inside_out(env, tmp_path):
    e = env()
    note = tmp_path / "notes" / "r.md"
    note.parent.mkdir()
    assert e.run("--note", str(note))[0] == 0
    assert note.is_file() and not e.note.exists()
    assert all(not p.name.endswith(".release.md") for p in e.out.rglob("*"))


# --- AC 10: the errors ------------------------------------------------------------------------------------------

def error_of(e: Env, *extra: str, **kw) -> str:
    code, out, err = e.run(*extra, **kw)
    assert code == 1 and out == "" and err.count("\n") == 1 and err.startswith("EXPORT ERROR: ")
    assert not e.out.exists() and not e.note.exists()
    return err[len("EXPORT ERROR: "):-1]


def test_error_bad_commit(env):
    e = env()
    assert error_of(e, commit="no-such-rev") == "--commit is not a commit: no-such-rev"
    assert error_of(e, commit="--all") == "--commit is not a commit: --all"


@pytest.mark.parametrize("version", ["1.2", "1.2.3.4", "v1.2.3", "1.2.x"])
def test_error_bad_version(env, version):
    assert error_of(env(), version=version) == "--version must be x.y.z, for example 1.2.3"


def test_error_last_not_a_folder(env, tmp_path):
    assert error_of(env(), "--last", str(tmp_path / "none")) == f"--last is not a folder: {tmp_path / 'none'}"


def test_error_note_inside_out_or_existing(env):
    e = env()
    inside = e.out / "n.md"
    assert error_of(e, "--note", str(inside)) == f"--note is inside --out: {inside}"
    e.note.write_text("x", encoding="utf-8")
    code, _, err = e.run()
    assert code == 1 and err == f"EXPORT ERROR: the note exists: {e.note}\n"


def test_error_note_equal_to_a_missing_out(env):
    e = env()
    assert error_of(e, "--note", str(e.out)) == f"--note is inside --out: {e.out}"


@pytest.mark.skipif(os.name != "posix", reason="a symlink needs a POSIX host")
def test_error_note_through_a_symlink_into_out(env, tmp_path):
    e = env()
    e.out.mkdir()
    link = tmp_path / "link"
    link.symlink_to(e.out)
    note = link / "n.md"
    code, out, err = e.run("--note", str(note))
    assert code == 1 and err == f"EXPORT ERROR: --note is inside --out: {note}\n"
    assert not any(e.out.iterdir())


@pytest.mark.skipif(os.name != "posix", reason="a symlink needs a POSIX host")
def test_error_note_is_a_dangling_symlink(env, tmp_path):
    e = env()
    e.note.symlink_to(tmp_path / "nowhere.md")
    code, out, err = e.run()
    assert code == 1 and err == f"EXPORT ERROR: the note exists: {e.note}\n"
    assert not e.out.exists() and not (tmp_path / "nowhere.md").exists()


def leftovers(e: Env) -> list[str]:
    """The names beside <dir> and the note other than the files of the fixture."""
    return sorted(p.name for p in e.tmp.iterdir() if p.name not in {"repo", "temp", "public.toml", "private.toml",
                                                                     "out", "out.release.md"})


@pytest.mark.parametrize("out_kind", ["missing", "empty"])
@pytest.mark.parametrize("fault", ["the note", "the tree"])
def test_an_os_error_is_1_line_and_leaves_no_partial_result(env, monkeypatch, out_kind, fault):
    e = env(files={"b/c.md": "c\n"})
    if out_kind == "empty":
        e.out.mkdir()
    if fault == "the note":
        def fail(*a, **kw):
            raise PermissionError(13, "Permission denied", str(e.note))
        monkeypatch.setattr(pe.os, "link", fail)
    else:
        real, calls = os.chmod, []

        def fail(path, mode, *a, **kw):  # the 3rd file that the install writes fails
            if e.temp not in Path(path).parents:
                calls.append(path)
            if len(calls) == 3:
                raise OSError(28, "No space left on device", str(path))
            return real(path, mode, *a, **kw)
        monkeypatch.setattr(pe.os, "chmod", fail)
    code, out, err = e.run()
    assert code == 1 and out == "" and err.count("\n") == 1
    assert err.startswith("EXPORT ERROR: ") and ("Permission denied" if fault == "the note" else "No space") in err
    assert (not e.out.exists()) if out_kind == "missing" else (e.out.is_dir() and not any(e.out.iterdir()))
    assert not e.note.exists() and leftovers(e) == []


def test_error_missing_argument_is_exit_1(env):
    env()
    assert pe.main(["--commit", "HEAD"]) == 1


def test_error_private_file_missing(env, tmp_path):
    e = env()
    e.private.unlink()
    assert error_of(e) == f"private file not found: {e.private}"


@pytest.mark.skipif(os.name != "posix", reason="the mode bits of a group and other users are POSIX")
@pytest.mark.parametrize("mode", [0o640, 0o604])
def test_error_private_file_readable_by_others(env, mode):
    e = env()
    e.private.chmod(mode)
    assert error_of(e) == f"private file can be read by a group or other users: {e.private} (chmod 600)"


def test_error_missing_version_file(env):
    e = env(config=CONFIG + "[[exclude]]\nglob = 'pyproject.toml'\n")
    assert error_of(e) == f"{e.config} version rule 1: the file is not in the result"


def test_error_secret_scan_missing(env):
    e = env()
    (e.repo / "scripts" / "secret-scan.sh").unlink()
    assert error_of(e) == "scripts/secret-scan.sh is missing"


def test_error_secret_scan_other_exit(env, monkeypatch, tmp_path):
    e = env()
    monkeypatch.setenv("WORKBENCH_DENYLIST", str(tmp_path / "none.txt"))  # secret-scan.sh exit 2
    assert error_of(e) == "scripts/secret-scan.sh gave exit 2"
    monkeypatch.delenv("WORKBENCH_DENYLIST")
    (e.repo / "scripts" / "known-message-hits.txt").write_text("not a sha\n", encoding="utf-8")  # exit 3
    assert error_of(e) == "scripts/secret-scan.sh gave exit 3"


def test_error_pytest_missing(env, monkeypatch):
    e = env()
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "pytest" else real(name, *a))
    assert error_of(e, "--tests") == "pytest is missing"


def test_error_tests_over_the_time_limit(env):
    e = env(config=CONFIG + "[export]\ntest_seconds = 2\n",
            files={"tests/test_slow.py": "import time\n\ndef test_slow():\n    time.sleep(60)\n"})
    assert error_of(e, "--tests") == "the tests ran over export.test_seconds (2)"


# --- AC 11: the new files export clean --------------------------------------------------------------------------

NEW = ["scripts/public_export.py", "config/public-export.toml", "config/public-private.example.toml",
       "docs/public-export.md", "tests/test_public_export.py"]


def test_new_files_hold_no_scan_hit():
    _, _, _, scans = pe.load_config(ROOT / "config" / "public-export.toml")
    files = {p: [(ROOT / p).read_text(encoding="utf-8"), 0] for p in NEW}
    for p in (ROOT / "tests" / "fixtures" / "public_export").rglob("*"):
        if p.is_file():
            files[p.relative_to(ROOT).as_posix()] = [p.read_text(encoding="utf-8"), 0]
    assert pe.own_scan(files, pe.matchers(scans, [])) == set()
