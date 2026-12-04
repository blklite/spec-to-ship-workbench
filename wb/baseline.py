"""The baseline of the secret guard: the hits that the owner reviewed once.

`guard.baseline_file` names a file outside the code clone, `work.home` and `state.home`. Each line is
`<class> <kind> <path> <sha256>`: the class of a hit, the kind of its source (`ignored` for an ignored file,
`tracked` for a line of the diff or of a commit), the path of its place with no `:<line>` and no prefix, and the
SHA-256 (lower case hex) of the bytes of that line of `guard.txt`. An entry accepts only a hit of its kind: an
ignored file that is committed later waits again. `#` lines and empty lines are skipped; any
other line is bad. Only a place with a path (`<path>:<line>`, `an ignored file, <path>:<line>`,
`a commit, <path>:<line>`) can be accepted. The kind and the path of a hit are fields that `scan_text` gives
(`guard.Place`) and `guard.hits` keeps: they are never parsed from the display text of a place. A bad file
fails closed: the item waits.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from pathlib import Path

from runner import ROOT, UsageError
from wb import state

HEX = re.compile(r"[0-9a-f]{64}")
KINDS = ("ignored", "tracked")
NO_WAIT = "no guard wait to read"


class BaselineError(Exception):
    """The baseline file is bad: the item waits, and the helper exits 2."""


def usable(kind, path) -> bool:
    """Whether a hit of this kind at this path can have an entry: False for a place with no path, or a path that
    can not be 1 line of the file."""
    return (kind in KINDS and isinstance(path, str) and path != ""
            and not any(unicodedata.category(c)[0] == "C" for c in path))


def digest(text: bytes) -> str:
    return hashlib.sha256(text).hexdigest()


def accepts(entries: set, cls: str, kind, path, text: bytes) -> bool:
    """Whether 1 entry accepts the hit of this class, kind and path, on the scan line text."""
    return usable(kind, path) and (cls, kind, path, digest(text)) in entries


def entry(cls: str, kind, path, text: bytes) -> str | None:
    """The entry line of a hit, or None when its place has no path. Never the text."""
    return f"{cls} {kind} {path} {digest(text)}" if usable(kind, path) else None


def load(cfg: dict) -> set | None:
    """The entries of guard.baseline_file as (class, kind, path, sha256), or None when it is not set."""
    table = cfg.get("guard")
    if table is None:
        return None
    if not isinstance(table, dict):
        raise BaselineError(f"{table}: [guard] is not a table")
    file = table.get("baseline_file")
    if file is None:
        return None
    if not isinstance(file, str) or not Path(file).is_absolute():
        raise BaselineError(f"{file}: the path is not absolute")
    from wb import intake  # here: intake imports push, which imports guard, which imports this module
    try:  # a NUL, or a link loop before Python 3.13 (RuntimeError): the item waits, never a crash
        real = Path(file).resolve()
        tops = [(name, top.resolve()) for name, top in
                (("the code clone", ROOT), ("work.home", intake.work_home(cfg)), ("state.home", state.home(cfg)))]
    except (OSError, RuntimeError, ValueError) as e:
        raise BaselineError(f"{file}: cannot resolve it: {getattr(e, 'strerror', None) or e}") from None
    for name, top in tops:
        if real == top or top in real.parents:
            raise BaselineError(f"{file}: the path is inside {name}")
    try:
        text = real.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise BaselineError(f"{file}: cannot read it: {getattr(e, 'strerror', None) or e}") from None
    entries = set()
    for k, line in enumerate(text.split("\n"), 1):
        line = line.removesuffix("\r")
        if not line or line.startswith("#"):
            continue
        cls, _, rest = line.partition(" ")
        kind, _, rest = rest.partition(" ")
        path, _, sha = rest.rpartition(" ")
        if not cls or not kind or not path:
            raise BaselineError(f"{file}: line {k}: not <class> <kind> <path> <sha256>")
        if kind not in KINDS:
            raise BaselineError(f"{file}: line {k}: the kind is not ignored or tracked")
        if not HEX.fullmatch(sha):
            raise BaselineError(f"{file}: line {k}: the hash is not 64 lower case hex characters")
        entries.add((cls, kind, path, sha))
    return entries


def helper(cfg: dict, item_id: str) -> list[str]:
    """The entry lines of the hits of the last guard wait of the item, sorted, with no duplicate."""
    try:
        load(cfg)  # a set baseline is checked first
    except BaselineError as e:
        raise UsageError(f"the secret guard did not run: {e}") from None
    folder = state.item_dir(cfg, item_id)
    try:
        hits = [json.loads(h) for h in (folder / "guard.hits").read_text(encoding="utf-8").splitlines()]
        lines = (folder / "guard.txt").read_bytes().split(b"\n")
    except (OSError, ValueError):
        raise UsageError(NO_WAIT) from None
    found = set()
    for h in hits:
        if (isinstance(h, dict) and isinstance(h.get("line"), int) and 0 < h["line"] <= len(lines)
                and isinstance(h.get("class"), str)):  # a hit with no kind or path (an old list) has no entry
            found.add(entry(h["class"], h.get("kind"), h.get("path"), lines[h["line"] - 1]))
    return sorted(found - {None})
