#!/usr/bin/env python3
"""Make the public tree of 1 commit of this repo, with a release note (docs/public-export.md).

python3 scripts/public_export.py --commit <rev> --out <dir> --version <x.y.z>
    [--config F] [--private F] [--last <dir>] [--note F] [--tests]

It reads the tree of <rev> with git archive, never the work tree, applies the rules of the config and then
those of the private file, scans the result, runs its tests on request and writes <dir> and the note. It
sends nothing anywhere: the publish is a separate step of the owner.

Exit: 0 done; 1 an error, nothing written; 2 a scan hit, nothing written; 4 a test failure, <dir> written
and no note.
"""

from __future__ import annotations

import argparse
import importlib.util
import io
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from wb.guard import find_bash  # noqa: E402

TEXTS = {
    "note_title": "Release {version}",
    "note_commit": "Main commit",
    "note_files": "Files against the last release",
    "note_rules": "Rules",
    "note_no_match": "Rules with no match",
    "note_scan": "Scan",
    "note_tests": "Tests",
    "added": "added",
    "changed": "changed",
    "removed": "removed",
    "none": "none",
    "scan_clean": "no hit",
    "tests_not_run": "not run",
    "tests_counts": "{passed} passed, {failed} failed",
    "done": "EXPORT OK: {out} - note {note}",
    "stop_scan": "EXPORT STOP: {count} scan hits",
    "stop_tests": "EXPORT STOP: tests failed - {failed} failed, {passed} passed",
}
FIELDS = {"note_title": ("version",), "tests_counts": ("passed", "failed"), "done": ("out", "note"),
          "stop_scan": ("count",), "stop_tests": ("failed", "passed")}
# kind: the keys it needs, and the optional keys with their default
KINDS = {
    "exclude": ({"glob": str}, {}),
    "clear": ({"glob": str}, {"keep_header": (bool, True)}),
    "replace": ({"glob": str, "regex": str, "replacement": str}, {"multiline": (bool, False)}),
    "version": ({"file": str, "regex": str, "replacement": str}, {}),
    "scan": ({"class": str, "regex": str}, {}),
}
PUBLIC_TABLES = {"export", "texts", "exclude", "clear", "replace", "version", "scan"}
PRIVATE_TABLES = {"names", "exclude", "replace"}
EXPORT = {"private_file": "~/.config/workbench/public-private.toml", "test_seconds": 1800}
VERSION = re.compile(r"\d+\.\d+\.\d+")
GIT_ID = ["-c", "user.name=public-export", "-c", "user.email=export@example.invalid", "-c", "commit.gpgsign=false",
          "-c", f"core.hooksPath={os.devnull}", "-c", "core.autocrlf=false"]


class ExportError(Exception):
    """1 line for stderr after `EXPORT ERROR: `; the export stops with exit 1 and writes nothing."""


class Parser(argparse.ArgumentParser):
    def error(self, message):  # argparse exits 2, which is the exit of a scan hit
        raise ExportError(message)


def git(*args: str, cwd: Path | None = None) -> bytes:
    r = subprocess.run(["git", *args], cwd=cwd or ROOT, capture_output=True)
    if r.returncode:
        raise ExportError(f"git {args[0]} failed")
    return r.stdout


def load_toml(path: Path) -> dict:
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except OSError:
        raise ExportError(f"{path}: cannot be read") from None
    except tomllib.TOMLDecodeError:
        raise ExportError(f"{path}: not valid TOML") from None  # the parser's message can quote a value


def glob_re(glob: str) -> re.Pattern:
    """`*` stays inside 1 folder, `**` crosses folders, and a glob that names a folder covers what is under it."""
    out, i, g = "", 0, glob.strip("/")
    while i < len(g):
        if g.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif g.startswith("**", i):
            out, i = out + ".*", i + 2
        else:
            out, i = out + {"*": "[^/]*", "?": "[^/]"}.get(g[i], re.escape(g[i])), i + 1
    return re.compile(f"(?:{out})(?:/.*)?", re.S)


def rules(path: Path, data: dict, kind: str, source: str) -> list[dict]:
    """The rules of 1 kind of 1 file, checked: a problem names the file and the rule number, never a value."""
    rows = data.get(kind, [])
    if not isinstance(rows, list):
        raise ExportError(f"{path} {kind}: want a list of tables")
    need, optional = KINDS[kind]
    out = []
    for n, row in enumerate(rows, 1):
        where = f"{path} {kind} rule {n}"
        if not isinstance(row, dict):
            raise ExportError(f"{where}: not a table")
        unknown = sorted(set(row) - set(need) - set(optional))
        if unknown:
            raise ExportError(f"{where}: unknown key {unknown[0]}")
        rule = {"kind": kind, "source": source, "n": n, "count": 0, "where": where}
        for key, typ in need.items():
            if not isinstance(row.get(key), typ):
                raise ExportError(f"{where}: {key} must be of type {typ.__name__}")
            rule[key] = row[key]
        for key, (typ, default) in optional.items():
            rule[key] = row.get(key, default)
            if not isinstance(rule[key], typ):
                raise ExportError(f"{where}: {key} must be of type {typ.__name__}")
        if "regex" in rule:
            try:
                rule["re"] = re.compile(rule["regex"], re.M if rule.get("multiline") or kind == "version" else 0)
            except re.error:
                raise ExportError(f"{where}: bad regex") from None
        if "replacement" in rule:  # checked here, so a rule whose glob selects no file is checked too
            try:
                rule["re"].subn(rule["replacement"], "")  # compiles the template; {version} is plain text to it
            except (re.error, IndexError):
                raise ExportError(f"{where}: bad replacement") from None
        if "glob" in rule:
            rule["match"] = glob_re(rule["glob"])
        out.append(rule)
    return out


def load_config(path: Path) -> tuple[dict, dict, list[dict], list[dict]]:
    """The export keys, the texts, the rules and the scan rows of the public config."""
    data = load_toml(path)
    unknown = sorted(set(data) - PUBLIC_TABLES)
    if unknown:
        raise ExportError(f"{path}: unknown table {unknown[0]}")
    export, texts = dict(EXPORT), dict(TEXTS)
    for table, into in (("export", export), ("texts", texts)):
        got = data.get(table, {})
        if not isinstance(got, dict):
            raise ExportError(f"{path} {table}: want a table")
        for key, value in got.items():
            if key not in into:
                raise ExportError(f"{path} {table}: unknown key {key}")
            if type(value) is not type(into[key]):
                raise ExportError(f"{path} {table}.{key}: must be of type {type(into[key]).__name__}")
            into[key] = value
    if export["test_seconds"] <= 0:
        raise ExportError(f"{path} export.test_seconds: must be more than 0")
    for key, fields in FIELDS.items():
        try:
            texts[key].format(**dict.fromkeys(fields, ""))
        except (KeyError, IndexError, ValueError):
            raise ExportError(f"{path} texts.{key}: a placeholder other than {', '.join(fields)}") from None
    kinds = [rules(path, data, kind, "public") for kind in ("exclude", "clear", "replace", "version")]
    return export, texts, [r for k in kinds for r in k], rules(path, data, "scan", "public")


def load_private(path: Path) -> tuple[list[str], list[dict]]:
    """The names and the rules of the private file, which only its owner can read."""
    if not path.is_file():
        raise ExportError(f"private file not found: {path}")
    if os.name == "posix" and path.stat().st_mode & 0o044:
        raise ExportError(f"private file can be read by a group or other users: {path} (chmod 600)")
    data = load_toml(path)
    unknown = sorted(set(data) - PRIVATE_TABLES)
    if unknown:
        raise ExportError(f"{path}: unknown table {unknown[0]}")
    names = data.get("names", [])
    if not isinstance(names, list):
        raise ExportError(f"{path} names: want a list of texts")
    for k, name in enumerate(names, 1):
        if not isinstance(name, str) or not name.strip():
            raise ExportError(f"{path} names entry {k}: want a text that is not empty")
    return names, rules(path, data, "exclude", "private") + rules(path, data, "replace", "private")


def read_tree(sha: str) -> dict[str, list]:
    """path: [text, or bytes when not UTF-8, and the mode] of each file of the commit."""
    files = {}
    with tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", sha))) as tar:
        for member in tar:
            if member.isdir():
                continue
            if not member.isfile():
                raise ExportError(f"not a regular file: {member.name}")
            data = tar.extractfile(member).read()
            try:
                data = data.decode("utf-8")
            except UnicodeDecodeError:
                pass
            files[member.name] = [data, 0o755 if member.mode & 0o100 else 0o644]
    return files


def sub(rule: dict, text: str, repl: str, whole: bool) -> str:
    try:
        if whole:
            text, n = rule["re"].subn(repl, text)
        else:  # line by line: a regex never reaches past the end of its line
            done = [rule["re"].subn(repl, line) for line in text.split("\n")]
            text, n = "\n".join(t for t, _ in done), sum(c for _, c in done)
    except (re.error, IndexError):
        raise ExportError(f"{rule['where']}: bad replacement") from None
    rule["count"] += n
    return text


def apply(files: dict[str, list], all_rules: list[dict], version: str) -> None:
    """The rules in the order of the kinds, the public rules of a kind before the private ones."""
    for kind in ("exclude", "clear", "replace", "version"):
        for rule in [r for r in all_rules if r["kind"] == kind and r["source"] == "public"] + \
                [r for r in all_rules if r["kind"] == kind and r["source"] == "private"]:
            if kind == "version":
                if rule["file"] not in files:
                    raise ExportError(f"{rule['where']}: the file is not in the result")
                f = files[rule["file"]]
                if isinstance(f[0], str):
                    f[0] = sub(rule, f[0], rule["replacement"].replace("{version}", version.replace("\\", r"\\")),
                               True)
                continue
            for path in [p for p in files if rule["match"].fullmatch(p)]:
                f = files[path]
                if kind == "exclude":
                    del files[path]
                    rule["count"] += 1
                elif kind == "clear":
                    lines = f[0].split("\n") if isinstance(f[0], str) else []
                    k = 0
                    while rule["keep_header"] and k < len(lines) and (lines[k].startswith("#") or not lines[k].strip()):
                        k += 1
                    f[0] = f[0] if lines and k == len(lines) else "".join(line + "\n" for line in lines[:k])
                    rule["count"] += 1
                elif isinstance(f[0], str):
                    f[0] = sub(rule, f[0], rule["replacement"], rule["multiline"])


def matchers(scans: list[dict], names: list[str]) -> list[tuple]:
    """(class, test, spans) of each [[scan]] regex and each private name: spans gives the matched (start, end)."""
    out = [(s["class"], s["re"].search, lambda text, r=s["re"]: [m.span() for m in r.finditer(text)])
           for s in scans]
    out += [(f"private:name:{k}", lambda text, t=name.casefold(): t in text.casefold() or None,
             lambda text, r=re.compile(re.escape(name), re.I): [m.span() for m in r.finditer(text)])
            for k, name in enumerate(names, 1)]
    return out


def own_scan(files: dict[str, list], tests: list[tuple]) -> set[tuple[str, int, str]]:
    """(path, line, class) of each hit of a [[scan]] regex or a private name; line 0 is the path itself."""
    hits = set()
    for path, (data, _) in files.items():
        text = data if isinstance(data, str) else data.decode("utf-8", "replace")  # a binary file is read too
        lines = [path] + text.split("\n")
        for number, line in enumerate(lines):
            hits.update((path, number, cls) for cls, test, _ in tests if test(line))
    return hits


def escape(text: str) -> str:
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text)


def flagged(paths: set[str], tmp: Path) -> set[str]:
    """The paths, and the parts of them between the slashes, that secret-scan.sh flags in its message mode.

    So a path of a hit is checked with the rules of secret-scan.sh itself: its patterns and the words of
    WORKBENCH_DENYLIST, whole-word and case-insensitive, which the own scan does not know.
    """
    items = sorted({item for path in paths for item in [path, *path.split("/")] if item})
    lines = [k for k, item in enumerate(items) for _ in item.split("\n")]  # the item of each line
    (tmp / "paths.txt").write_text("".join(item + "\n" for item in items), encoding="utf-8")
    return {items[lines[n - 1]] for _, n, _ in secret_scan(["--message", str(tmp / "paths.txt")])
            if 0 < n <= len(lines)}


def shown(path: str, tests: list[tuple], secret: set[str] = frozenset()) -> str:
    """The path of a hit for the screen: each matched span is <redacted> and a control character is escaped.

    A part of the path in secret (the flags of secret-scan.sh) is <redacted> whole; a flag on the path that no
    part shows makes the whole path <redacted>.
    """
    found, at = [], 0
    for part in path.split("/"):
        if part in secret:
            found.append((at, at + len(part)))
        at += len(part) + 1
    if path in secret and not found:
        return "<redacted>"
    spans = []
    for start, end in sorted([span for _, _, find in tests for span in find(path) if span[1] > span[0]] + found):
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])
    parts, at = [], 0
    for start, end in spans:
        parts.append(path[at:start])
        at = end
    parts.append(path[at:])
    if any(test("<redacted>".join(parts)) for _, test, _ in tests):  # a match that no span showed, or a new one
        return "<redacted>"
    return "<redacted>".join(escape(p) for p in parts)


def secret_scan(args: list[str]) -> set[tuple[str, int, str]]:
    """The hits of scripts/secret-scan.sh, as (path, line, class); WORKBENCH_DENYLIST goes through."""
    script = ROOT / "scripts" / "secret-scan.sh"
    if not script.is_file():
        raise ExportError("scripts/secret-scan.sh is missing")
    bash, reason = find_bash()
    if bash is None:
        raise ExportError(reason)
    r = subprocess.run([bash, str(script), *args], capture_output=True, text=True)
    if r.returncode not in (0, 1):
        raise ExportError(f"scripts/secret-scan.sh gave exit {r.returncode}")
    hits = set()
    for line in r.stdout.splitlines():
        place, _, cls = line.rpartition(" ")
        label, _, number = place.rpartition(":")
        path = re.sub(r"^(WORKTREE|[0-9a-f]{40}):", "", label)
        hits.add((path, int(number) if number.isdigit() else 0, cls))
    return hits


def write(files: dict[str, list], folder: Path) -> None:
    for path, (data, mode) in sorted(files.items()):
        target = folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
        os.chmod(target, mode)


def install(files: dict[str, list], out: Path, note: Path | None = None, text: str = "") -> None:
    """Build <dir> and the note beside their targets, then move them in, each only if its target is free.

    On a failure nothing stays: <dir> is as found (missing, or an empty folder again) and there is no note.
    """
    out = out.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{out.name}.export-", dir=out.parent))
    staged_note = note.parent / f".{note.name}.{secrets.token_hex(6)}.tmp" if note else None
    was_empty = out.is_dir()
    try:
        write(files, stage / "tree")
        if staged_note:
            with open(staged_note, "x", encoding="utf-8") as f:
                f.write(text)
        if was_empty:
            out.rmdir()  # refuses a folder that is no longer empty
        try:
            os.rename(stage / "tree", out)  # refuses a target that is a file or a folder that is not empty
        except OSError:
            if was_empty:
                out.mkdir(exist_ok=True)
            raise
        if staged_note:
            try:
                os.link(staged_note, note)  # refuses a note that exists, a dangling symlink too
            except OSError:
                os.rename(out, stage / "tree")
                if was_empty:
                    out.mkdir()
                raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        if staged_note:
            staged_note.unlink(missing_ok=True)


def run_tests(folder: Path, seconds: int) -> tuple[bool, int, int]:
    """(green, passed, failed) of pytest in folder; failed counts the errors too."""
    if importlib.util.find_spec("pytest") is None:
        raise ExportError("pytest is missing")
    proc = subprocess.Popen([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=folder,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"), start_new_session=os.name == "posix")
    try:
        out, _ = proc.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # the tests' own children too
            except ProcessLookupError:
                pass
        proc.kill()
        proc.communicate()
        raise ExportError(f"the tests ran over export.test_seconds ({seconds})") from None
    last = next((line for line in reversed(out.splitlines()) if line.strip()), "")
    counts = {kind.rstrip("s"): int(n) for n, kind in re.findall(r"(\d+) (passed|failed|errors?)\b", last)}
    if proc.returncode:
        sys.stderr.write(out)
    return proc.returncode == 0, counts.get("passed", 0), counts.get("failed", 0) + counts.get("error", 0)


def changes(files: dict[str, list], last: Path | None) -> tuple[list[str], list[str], list[str]]:
    """The files added, changed and removed against the folder of the last release (its .git aside)."""
    if last is None:
        return sorted(files), [], []
    old = {}
    for folder, dirs, names in os.walk(last):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in names:
            path = Path(folder, name)
            old[path.relative_to(last).as_posix()] = path.read_bytes()
    data = {p: d.encode("utf-8") if isinstance(d, str) else d for p, (d, _) in files.items()}
    return (sorted(p for p in data if p not in old), sorted(p for p in data if p in old and old[p] != data[p]),
            sorted(p for p in old if p not in data))


def note_text(t: dict, version: str, sha: str, files: tuple, all_rules: list[dict], tests: str) -> str:
    lines = [f"# {t['note_title'].format(version=version)}", "", f"## {t['note_commit']}", "", sha, "",
             f"## {t['note_files']}", ""]
    lines += [f"- {t[word]}: `{p}`" for word, paths in zip(("added", "changed", "removed"), files) for p in paths]
    lines += [] if any(files) else [f"- {t['none']}"]
    lines += ["", f"## {t['note_rules']}", ""]
    lines += [f"- {r['source']} {r['kind']} {r['n']}: {r['count']}" for r in all_rules] or [f"- {t['none']}"]
    lines += ["", f"## {t['note_no_match']}", ""]
    lines += [f"- {r['source']} {r['kind']} {r['n']}" for r in all_rules if not r["count"]] or [f"- {t['none']}"]
    lines += ["", f"## {t['note_scan']}", "", t["scan_clean"], "", f"## {t['note_tests']}", "", tests, ""]
    return "\n".join(lines)


def stop_scan(hits: set, t: dict, tests: list[tuple], tmp: Path) -> int:
    secret = flagged({path for path, _, _ in hits}, tmp)
    for path, number, cls in sorted((shown(path, tests, secret), number, cls) for path, number, cls in hits):
        print(f"SCAN HIT {path}:{number} {cls}")
    print(t["stop_scan"].format(count=len(hits)))
    return 2


def scan_note(text: str, note: Path, tmp: Path, tests: list[tuple]) -> set[tuple[str, int, str]]:
    (tmp / "note.md").write_text(text, encoding="utf-8")
    return secret_scan(["--message", str(tmp / "note.md")]) | own_scan({note.name: [text, 0]}, tests)


def inside_repo(path: Path) -> str | None:
    """The repo-relative path of a file in the repo that holds the script, else None."""
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return None


def export(args, tmp: Path) -> int:
    if not VERSION.fullmatch(args.version):
        raise ExportError("--version must be x.y.z, for example 1.2.3")
    out = Path(os.path.abspath(args.out))  # abspath drops a trailing /
    if out.exists() and not out.is_dir():
        raise ExportError(f"--out is not a folder: {out}")
    if out.is_dir() and any(out.iterdir()):
        raise ExportError(f"--out is not empty: {out}")
    note = Path(os.path.abspath(args.note)) if args.note else out.parent / f"{out.name}.release.md"
    if any(n == o or o in n.parents for n, o in ((note, out), (note.resolve(), out.resolve()))):
        raise ExportError(f"--note is inside --out: {note}")
    if note.exists() or note.is_symlink():
        raise ExportError(f"the note exists: {note}")
    if not note.parent.is_dir():
        raise ExportError(f"the folder of the note does not exist: {note.parent}")
    last = Path(args.last) if args.last else None
    if last is not None and not last.is_dir():
        raise ExportError(f"--last is not a folder: {last}")
    export_keys, t, public, scans = load_config(Path(args.config) if args.config else
                                                ROOT / "config" / "public-export.toml")
    private_file = Path(args.private or os.path.expanduser(export_keys["private_file"]))
    names, private = load_private(private_file)
    if args.commit.startswith("-"):
        raise ExportError(f"--commit is not a commit: {args.commit}")
    try:
        sha = git("rev-parse", "--verify", "--quiet", f"{args.commit}^{{commit}}").decode().strip()
    except ExportError:
        raise ExportError(f"--commit is not a commit: {args.commit}") from None

    files = read_tree(sha)
    committed = inside_repo(private_file)
    if committed in files:
        raise ExportError(f"the private file is in the commit: {committed}")
    all_rules = public + private
    apply(files, all_rules, args.version)
    copy = tmp / "result"
    write(files, copy)
    git("init", "-q", cwd=copy)
    git("add", "-f", "-A", cwd=copy)  # a file that a .gitignore of the result hides is scanned too
    git(*GIT_ID, "commit", "-q", "-m", "public export", cwd=copy)
    tests = matchers(scans, names)
    moved = changes(files, last)
    # the note as far as it is known before the tests: a hit in it stops the export before a test runs
    draft = note_text(t, args.version, sha, moved, all_rules, "")
    hits = secret_scan([str(copy)]) | own_scan(files, tests) | scan_note(draft, note, tmp, tests)
    if hits:
        return stop_scan(hits, t, tests, tmp)

    result = t["tests_not_run"]
    if args.tests:
        green, passed, failed = run_tests(copy, export_keys["test_seconds"])
        if not green:
            install(files, out)
            print(t["stop_tests"].format(failed=failed, passed=passed))
            return 4
        result = t["tests_counts"].format(passed=passed, failed=failed)

    text = note_text(t, args.version, sha, moved, all_rules, result)
    hits = scan_note(text, note, tmp, tests)
    if hits:
        return stop_scan(hits, t, tests, tmp)
    install(files, out, note, text)
    print(t["done"].format(out=out, note=note))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = Parser(description="Make the public tree of 1 commit, with a release note.")
    p.add_argument("--commit", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--config")
    p.add_argument("--private")
    p.add_argument("--last")
    p.add_argument("--note")
    p.add_argument("--tests", action="store_true")
    tmp = None
    try:
        args = p.parse_args(argv)
        tmp = Path(tempfile.mkdtemp(prefix="public-export-"))
        return export(args, tmp)
    except ExportError as e:
        print(f"EXPORT ERROR: {e}", file=sys.stderr)
        return 1
    except OSError as e:  # a disk or folder problem: 1 line, and install() left no partial result
        what = e.strerror or type(e).__name__
        print(f"EXPORT ERROR: {escape(what)}" + (f": {escape(str(e.filename))}" if e.filename else ""),
              file=sys.stderr)
        return 1
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
