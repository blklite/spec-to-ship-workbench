#!/usr/bin/env python3
"""The test wrapper of a builder or rework step (wb/README.md).

python3 wb-test.py --log-dir <dir> [pytest args...]

It runs pytest with the args, writes the whole console output to
<dir>/<stem>.log and the JUnit XML to <dir>/<stem>.xml, and prints a summary:
the counts, each failing test with its message and the last 15 lines of its
text, and the log path. When the XML cannot be read it prints the raw output.
The exit code is the one of pytest; a bad argument exits 2 and runs no pytest.
Standard library only: a step starts it from a read-only inputs folder.
"""

from __future__ import annotations

import datetime as dt
import os
import signal
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

USAGE = "usage: python3 wb-test.py --log-dir <dir> [pytest args...]"
TAIL = 15
# the credential variables of runner/adapters/claude.py: a test that prints its environment logs none of them
SECRET_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def new_log(folder: Path) -> tuple[str, int]:
    """A stem test-<UTC time>-<n> whose .log and .xml did not exist, and the open fd of that .log."""
    now, n = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S"), 1
    while True:
        stem = f"test-{now}-{n}"
        n += 1
        if (folder / f"{stem}.xml").exists():  # an old XML would pass for the summary of a run that wrote none
            continue
        try:
            return stem, os.open(folder / f"{stem}.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue


def summary(xml: Path) -> list[str] | None:
    """The count line and the block of each failure or error, or None when the XML or its counts cannot be read."""
    try:
        root = ET.parse(xml).getroot()
        suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
        failures, errors, skipped = (sum(int(s.attrib[k]) for s in suites) for k in ("failures", "errors", "skipped"))
    except (OSError, ET.ParseError, KeyError, ValueError, LookupError):  # LookupError: an unknown encoding
        return None
    if not suites:
        return None
    passed = sum(not any(el.tag in ("failure", "error", "skipped") for el in case) for case in root.iter("testcase"))
    lines = [f"WB-TEST: passed {passed}, failed {failures}, errors {errors}, skipped {skipped}"]
    for case in root.iter("testcase"):
        for el in case:
            if el.tag not in ("failure", "error"):
                continue
            lines.append(f"{'FAILED' if el.tag == 'failure' else 'ERROR'} {case.get('classname', '')}::"
                         f"{case.get('name', '')}")
            lines += ["  " + x for x in (el.get("message") or "").splitlines()[:1]]
            text = (el.text or "").splitlines()
            lines += ["  " + x for x in text[-TAIL:]]
            if len(text) > TAIL:
                lines.append(f"  ... {len(text) - TAIL} more lines in the log")
            lines.append("")
    return lines


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] != "--log-dir" or not argv[1]:
        print(USAGE, file=sys.stderr)
        return 2
    folder = Path(argv[1])
    try:
        folder.mkdir(parents=True, exist_ok=True)
        stem, fd = new_log(folder)
    except OSError as e:
        print(f"wb-test: cannot make the log in {folder}: {e}", file=sys.stderr)
        return 2
    log, xml = folder / f"{stem}.log", folder / f"{stem}.xml"
    sys.stdout.flush()
    with os.fdopen(fd, "wb") as out:  # the bytes of pytest go to the log as they are: nothing is cut
        code = subprocess.run([sys.executable, "-m", "pytest", f"--junitxml={xml}", *argv[2:]],
                              stdout=out, stderr=subprocess.STDOUT,
                              env={k: v for k, v in os.environ.items() if k not in SECRET_ENV}).returncode
    lines = summary(xml)
    write = sys.stdout.buffer.write
    if lines is None:
        raw = log.read_bytes()
        write(raw if raw.endswith(b"\n") or not raw else raw + b"\n")
        lines = ["WB-TEST: the output could not be parsed; the raw output is above"]
    lines.append(f"WB-TEST LOG: {log}")
    write(("\n".join(lines) + "\n").encode("utf-8", "replace"))
    sys.stdout.flush()
    if code < 0:  # pytest died of a signal: the wrapper dies of the same one, so the caller sees what pytest did
        for act in (lambda: signal.signal(-code, signal.SIG_DFL), lambda: os.kill(os.getpid(), -code)):
            try:  # SIGKILL takes no handler: the reset fails, and the kill is still sent
                act()
            except (OSError, ValueError):
                pass
        return 128 - code  # a signal whose default is not to end the process: the shell form
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
