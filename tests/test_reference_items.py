"""the reference items, their results
table and their docs."""

from __future__ import annotations

import subprocess
import tomllib

import pytest

from conftest import ROOT
from runner import reference

REF = ROOT / "reference"
FOLDERS = sorted(p for p in REF.iterdir() if p.is_dir())


def _max_bytes() -> int:
    with (ROOT / "config" / "workbench.example.toml").open("rb") as f:
        return tomllib.load(f)["specs"]["max_kb"] * 1024


def _item(folder) -> dict:
    with (folder / "item.toml").open("rb") as f:
        return tomllib.load(f)


def test_the_2_items_of_the_ruling():
    assert {f.name for f in FOLDERS} >= {n for n in {"180", "304"} if (REF / n).is_dir()}
    assert {i["id"] for i in reference.items(REF)} == {f.name for f in FOLDERS}


@pytest.mark.parametrize("folder", FOLDERS, ids=lambda p: p.name)
def test_each_item_has_the_3_files(folder):
    for name in ("item.toml", "spec.md", "expected.md"):
        assert (folder / name).is_file(), name
    item = _item(folder)
    assert (item["id"], item["step"]) == (folder.name, "spec-check")
    assert isinstance(item["reconstructed"], bool)


@pytest.mark.parametrize("folder", FOLDERS, ids=lambda p: p.name)
def test_the_spec_is_at_most_the_size_limit(folder):
    assert 0 < len((folder / "spec.md").read_bytes()) <= _max_bytes()


@pytest.mark.parametrize("folder", FOLDERS, ids=lambda p: p.name)
def test_the_base_is_in_the_history(folder):
    git = ["git", "-C", str(ROOT)]
    shallow = subprocess.run([*git, "rev-parse", "--is-shallow-repository"], capture_output=True, text=True)
    if shallow.stdout.strip() == "true":
        pytest.skip("a shallow clone has no full history")
    base = _item(folder)["base"]
    done = subprocess.run([*git, "merge-base", "--is-ancestor", base, "HEAD"], capture_output=True, text=True)
    assert done.returncode == 0, f"{base} is not in the history of HEAD"


@pytest.mark.parametrize("folder", FOLDERS, ids=lambda p: p.name)
def test_expected_holds_the_verdict_and_the_findings(folder):
    text = (folder / "expected.md").read_text(encoding="utf-8")
    assert "**Verdict:**" in text
    assert "- **F1 " in text


def test_the_bases_and_marks_of_the_ruling():
    assert not (REF / "180").is_dir() or (_item(REF / "180")["base"], _item(REF / "180")["reconstructed"]) == ("b82ffce", True)
    assert not (REF / "304").is_dir() or _item(REF / "304")["base"] == "aab4be3"
    assert not (REF / "180").is_dir() or "SPEC-CHECK 180: QUESTIONS - 2 questions" in (REF / "180" / "expected.md").read_text(encoding="utf-8")


def test_the_results_have_a_claude_row_with_a_source_for_each_item():
    lines = (REF / "results.md").read_text(encoding="utf-8").splitlines()
    header = next(line for line in lines if line.startswith("| date |"))
    assert [c.strip() for c in header.strip("|").split("|")] == list(reference.COLUMNS)
    rows = [[c.strip() for c in line.strip("|").split("|")] for line in lines
            if line.startswith("| 20")]
    for folder in FOLDERS:
        claude = [r for r in rows if r[1] == folder.name and r[2] == "claude"]
        assert claude and claude[0][-1], folder.name


def test_the_docs_name_the_files_the_command_and_the_rule():
    text = (REF / "README.md").read_text(encoding="utf-8")
    for part in ("`item.toml`", "`spec.md`", "`expected.md`", "`results.md`",
                 "python -m runner.reference --runner R [--item ID] [--timeout S]", "## The rule"):
        assert part in text, part
    contract = (ROOT / "process" / "runner-contract.md").read_text(encoding="utf-8")
    assert "A new runner runs them before a role maps to it" in contract
    assert "](../reference/README.md)" in contract
    runner_readme = (ROOT / "runner" / "README.md").read_text(encoding="utf-8")
    assert "| `opencode` |" in runner_readme and "`env(table, folder)`" in runner_readme
    assert "opencode, not aider" in runner_readme


def test_no_role_maps_to_the_local_runner():
    from runner import config

    personas = config.load_personas(ROOT / "config" / "personas.example.toml")
    assert "opencode-local" not in {config.role_runner(personas, r) for r in personas["roles"]}
