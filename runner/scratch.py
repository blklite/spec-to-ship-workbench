"""Scratch folders: the names that `python -m wb scratch sweep` may delete, and
a folder of such a name that is removed at the end of its use.

A scratch name is 1 of: (pt|bt|cr)<id>[-<suffix>], gate-tests-baseline-<suffix>
or reference-<id>-<suffix>, with <id> digits and 1 optional letter and <suffix>
of A-Z, a-z, 0-9 and _. Standard library only: runner/ imports no wb module.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

NAME = re.compile(r"(?:(?:pt|bt|cr)[0-9]+[A-Za-z]?(?:-[A-Za-z0-9_]+)?"
                  r"|gate-tests-baseline-[A-Za-z0-9_]+|reference-[0-9]+[A-Za-z]?-[A-Za-z0-9_]+)")


def remove(path: Path) -> None:
    def writable(func, p, _exc):  # git makes its object files read-only (Windows)
        os.chmod(p, stat.S_IWRITE)
        func(p)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=writable)
    else:
        shutil.rmtree(path, onerror=writable)


@contextmanager
def folder(prefix: str):
    """A new folder <prefix><8 characters> in the temp folder, removed on each exit. prefix ends with - and
    gives a scratch name, so a folder that a kill leaves is swept."""
    if not prefix.endswith("-") or not NAME.fullmatch(prefix + "a"):
        raise ValueError(f"not a scratch name prefix: {prefix!r}")
    path = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield path
    finally:
        remove(path)
