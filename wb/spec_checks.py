"""Read the `## Checks` section of a spec to tell whether it asks for a second-model review.

Ported byte for byte from `spec_asks` of the delivery gate (`workbench/delivery_check.py`,
commit `6d9894b2`, gate changes 514, 533, 608, 647, 661) so `wb` and the gate agree.
"""

from __future__ import annotations

import re
from pathlib import Path

CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)[^\n]*?(?<!`)\1(?!`)")
SENTENCE_END = re.compile(r"\n|(?<=[.;])\s")
ASKS = re.compile(r"(?:codex|\bsecond\b)[^.;]*review|review[^.;]*(?:codex|\bsecond[- ]model\b)", re.I)
NOT_AN_ASK = ("optional", "not used", "does not use", "not required", "not needed")
REVIEW_WORDS = r"\b(?:codex|(?:codex\s+)?second(?:[- ]model)?)\s+review"
CLAUSE_END = r"\s*(?:\([^)]*\))?(?=\s*(?:[.,;]|$))"
SAYS_NO = re.compile(
    rf"\bno\s+{REVIEW_WORDS}{CLAUSE_END}|{REVIEW_WORDS}\s*:\s*(?:no|none){CLAUSE_END}",
    re.I,
)
CHECKS_HEADING = re.compile(r"## Checks(?!\w)")


def checks_section(spec_text: str) -> str:
    r"""The text of every `## Checks` section, joined with a line end: the section cut of `spec_checks` of the
    gate at `6d9894b2`. Lines split at `\n` only, a trailing `\r` removed; each line that starts with `## `
    starts a section, and a section whose heading matches `## Checks(?!\w)` is read (`## Checksums` is not).
    No fence rule: the gate has none, and the 2 repositories must agree."""
    sections, lines = [], None
    for line in spec_text.split("\n"):
        line = line.removesuffix("\r")
        if line.startswith("## "):
            lines = [] if CHECKS_HEADING.match(line) else None
            if lines is not None:
                sections.append(lines)
        elif lines is not None:
            lines.append(line)
    return "\n".join("\n".join(lines) for lines in sections)


def checks_ask_second_review(checks: str) -> bool:
    """Whether the Checks text asks for a second-model review: code spans removed, split into
    sentences, `no ... review` / `... review: no|none` clauses blanked to `;`, and cancel words
    checked per sentence."""
    sentences = SENTENCE_END.split(CODE_SPAN.sub("", checks))
    return any(ASKS.search(SAYS_NO.sub(";", s)) and not any(w in s.lower() for w in NOT_AN_ASK) for s in sentences)


def asks_second_review(spec_text: str) -> bool:
    """Whether a spec's `## Checks` section asks for a second-model review."""
    return checks_ask_second_review(checks_section(spec_text))


def file_asks_second_review(path: str | None) -> tuple[bool, str | None]:
    """Read the spec at `path` and return `(asks, error)`; a missing or unreadable path gives `(False, why)`."""
    if not path:
        return False, "no spec path"
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return False, f"{path}: {e}"
    return asks_second_review(text), None
