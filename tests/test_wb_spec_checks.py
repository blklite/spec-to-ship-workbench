"""wb's second-review ask rule agrees with the delivery gate."""

from __future__ import annotations

import json
import re

import pytest

from conftest import ROOT

FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "second_review_asks.json").read_text(encoding="utf-8"))
CASES = FIXTURE["cases"]


def test_ported_patterns_and_docstring_match_the_gate_fixture():
    from wb import spec_checks

    rule = FIXTURE["rule"]
    assert spec_checks.CODE_SPAN.pattern == rule["CODE_SPAN"]
    assert spec_checks.SENTENCE_END.pattern == rule["SENTENCE_END"]
    assert spec_checks.ASKS.pattern == rule["ASKS"]
    assert spec_checks.ASKS.flags & re.IGNORECASE
    assert list(spec_checks.NOT_AN_ASK) == rule["NOT_AN_ASK"]
    assert spec_checks.REVIEW_WORDS == rule["REVIEW_WORDS"]
    assert spec_checks.CLAUSE_END == rule["CLAUSE_END"]
    assert spec_checks.SAYS_NO.pattern == rule["SAYS_NO"]
    assert spec_checks.SAYS_NO.flags & re.IGNORECASE
    doc = spec_checks.__doc__ or ""
    for pin in ("workbench/delivery_check.py", "6d9894b2", "514", "533", "608", "647", "661"):
        assert pin in doc, pin


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_asks_second_review_agrees_with_the_gate(case):
    from wb import spec_checks

    assert spec_checks.checks_ask_second_review(case["text"]) is case["asks"]
    spec = f"# Example\n\n## Checks (Low tier)\n\n{case['text']}\n## Delivery\n\n1 PR.\n"
    assert spec_checks.asks_second_review(spec) is case["asks"]


@pytest.mark.parametrize("spec,expected", [
    ("", False),
    ("# Title\n\n## Story\nCodex second review.\n\n## Delivery\nCodex second review.\n", False),
    ("# Title\n\n## Checks\n- Codex second review.\n", True),
    ("# Title\n\n## Checks   \n- Codex second review.\n", True),
    ("# Title\n\n## Checks (Low tier)\n- A second-model review.\n", True),
    ("# Title\n\n## Checks (Medium tier)\n- Codex second review.\n\n## Delivery\n1 PR.\n", True),
    ("# Title\n\n## Checksum\n- Codex second review.\n", False),
    ("# Title\n\n## Checks\n- Unit tests.\n\n## Delivery\n- Codex second review.\n", False),
    ("# Title\n\n## Checks\n### Extra\n- Codex second review.\n\n## Delivery\n1 PR.\n", True),
    ("# Title\r\n\r\n## Checks (Low tier)\r\n- Codex second review.\r\n\r\n## Delivery\r\n1 PR.\r\n", True),
    ("# Title\r\n\r\n## Checks\r\n- Unit tests.\r\n\r\n## Delivery\r\n- Codex second review.\r\n", False),
    ("# Title\n\n## Story\n```md\n## Checks\n- Unit tests.\n```\n\n## Checks\n- Codex second review.\n", True),
    ("# Title\n\n## Checks\n```text\n## Open questions\n```\n- Codex second review.\n\n## Delivery\n1 PR.\n", False),
    ("# Title\n\n## Checks\n```text\n- Codex second review.\n```\n- Unit tests.\n\n## Delivery\n1 PR.\n", True),
    ("# Title\n\n## Checks\n~~~text\n## Example\n- Codex second review.\n~~~\n- Unit tests.\n", False),
    ("# Title\n\n## Checks\n~~~text\n## Example\n~~~\n- Codex second review.\n", False),
])
def test_checks_section_cut(spec, expected):
    """No fence rule (rework round 1): a fenced `## ` line cuts the section and a fenced ask is read, as the gate."""
    from wb import spec_checks

    assert spec_checks.asks_second_review(spec) is expected


SPEC_CASES = FIXTURE["spec_cases"]


@pytest.mark.parametrize("case", SPEC_CASES, ids=[c["name"] for c in SPEC_CASES])
def test_whole_spec_agrees_with_the_gate_section_cut(case):
    """Rework round 1: the gate's section cut (spec_checks of delivery_check.py at 6d9894b2), with no fence rule."""
    from wb import spec_checks

    assert spec_checks.asks_second_review(case["spec"]) is case["asks"]


def test_checks_heading_is_the_gate_pattern():
    from wb import spec_checks

    assert spec_checks.CHECKS_HEADING.pattern == r"## Checks(?!\w)"
    assert not hasattr(spec_checks, "FENCE")


def test_file_asks_second_review_reads_file_and_handles_missing_or_unreadable(tmp_path):
    from wb import spec_checks

    asking = tmp_path / "ask.md"
    asking.write_text("# T\n\n## Checks\n- Codex second review.\n", encoding="utf-8")
    assert spec_checks.file_asks_second_review(str(asking)) == (True, None)

    plain = tmp_path / "plain.md"
    plain.write_text("# T\n\n## Checks\n- Unit tests.\n", encoding="utf-8")
    assert spec_checks.file_asks_second_review(str(plain)) == (False, None)

    for bad in (None, "", str(tmp_path / "missing.md")):
        asks, err = spec_checks.file_asks_second_review(bad)
        assert asks is False and isinstance(err, str) and err

    binary = tmp_path / "bad.md"
    binary.write_bytes(b"\xff\xfe## Checks\n- Codex second review.\n")
    asks, err = spec_checks.file_asks_second_review(str(binary))
    assert asks is False and isinstance(err, str) and err
