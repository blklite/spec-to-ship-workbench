"""the runner docs state the contract, the status line says the
runner core exists, and the runner uses the standard library only."""

from __future__ import annotations

import ast
import re
import sys

import pytest

from conftest import ROOT

RUNNER = ROOT / "runner"


def test_runner_readme_states_the_contract():
    text = (RUNNER / "README.md").read_text(encoding="utf-8")
    for heading in ("## The adapter contract", "## Add an adapter", "## Runners", "## The result"):
        assert heading in text
    for fn in ("validate(name, table)", "program(table)", "argv(table, exe, folder)", "parse(stdout, table)"):
        assert fn in text
    for status in ("OK", "INVALID", "TIMEOUT", "UNAVAILABLE", "FAILED"):
        assert f"| `{status}` |" in text


def test_runner_readme_links_resolve():
    text = (RUNNER / "README.md").read_text(encoding="utf-8")
    links = re.findall(r"\]\(([^)#\s]+)\)", text)
    assert links
    for target in links:
        assert (RUNNER / target).resolve().exists(), target


def test_status_lines_say_the_runner_core_exists():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    status = next(line for line in readme.splitlines() if line.startswith("**Status:"))
    assert "runner core is here" in status and "host part of the stage machine is here" in status
    assert "With no host" in status and "comes with its own item" not in status
    contract = (ROOT / "process" / "runner-contract.md").read_text(encoding="utf-8")
    assert "The runner core exists" in contract and "Its host setup is in [wb/README.md](../wb/README.md)" in contract
    assert "With no host" in contract and "comes next" not in contract and "Until the stage machine" not in contract
    assert "](../runner/README.md)" in contract


def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            yield node.module.split(".")[0]


@pytest.mark.parametrize("path", sorted(RUNNER.rglob("*.py")), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_runner_uses_the_standard_library_only(path):
    for name in _imports(path):
        assert name == "runner" or name == "__future__" or name in sys.stdlib_module_names, name


def test_runner_readme_states_the_fence_rule_and_the_usd_key():
    """The checks of AC 4."""
    text = (RUNNER / "README.md").read_text(encoding="utf-8")
    rule = text.split("**The allowed last lines**", 1)[1].split("\n\n", 1)[0]
    assert "the last non-empty line inside that block is the last line" in rule
    assert "Text after the closing fence, an empty block, a closing fence with no opener" in rule
    assert "dollars (`usd`)" in text


def test_runner_readme_states_the_guard_and_the_host_parts():
    """The checks of AC 8."""
    text = (RUNNER / "README.md").read_text(encoding="utf-8")
    assert "**The guard.** Any runner table may have `guard`" in text
    assert "The runner core makes no scan: `python -m runner.step` alone" in text
    for need in ("detached", "pushes the branch", "interrupted step", "scripts/wrap-step.sh"):
        assert need in text, need


def test_runner_readme_states_the_reply_file():
    """The checks of AC 7."""
    text = (RUNNER / "README.md").read_text(encoding="utf-8")
    assert "`reply.txt`" in text and "--output-format stream-json --verbose" in text


def test_the_readme_states_the_credentials_file_and_the_capture_failure():
    """the file rule, the closed door and the capture failure."""
    text = (RUNNER / "README.md").read_text(encoding="utf-8")
    for need in (".credentials.json", "CLAUDE_CONFIG_DIR", "20 or more characters", "no credential to redact",
                 "the credentials file of the CLI can not be read", "the output capture failed"):
        assert need in text, need


def test_runner_readme_names_the_antigravity_adapter_its_keys_and_the_sign_in_gap():
    text = (RUNNER / "README.md").read_text(encoding="utf-8")
    assert "| `antigravity` |" in text and "`require_reads`" in text and "[runners.neon]" in text
    assert 'adapter = "antigravity"' in text and 'model = "gemini-4-neon-high"' in text
    assert "scripts/wrap-neon.sh" in text and "SIGKILL" in text and "a denied call may still count" in text
    rule2 = (ROOT / "process" / "sandbox.md").read_text(encoding="utf-8").split("2. **Files.**")[1].split("\n3. ")[0]
    assert "wrap-neon.sh" in rule2 and "sign-in files" in rule2 and "A KILL can not be trapped" in rule2


def test_the_docs_state_the_neon_build_wrap_the_shim_and_the_nested_log():
    """The checks of AC 5."""
    rule2 = (ROOT / "process" / "sandbox.md").read_text(encoding="utf-8").split("2. **Files.**")[1].split("\n3. ")[0]
    assert "build wrap" in rule2 and "the shell can read" in rule2 and "telemetry" in rule2
    assert "the runner deletes them after a timeout" in rule2 and "can stay in the step home" not in rule2
    text = (RUNNER / "README.md").read_text(encoding="utf-8")
    for need in ('"write"]', "neon-claude-shim.py", "nested.jsonl", ".wb-nested.jsonl", "WB_NEON_REVIEW=1",
                 "quota stop: ", "quota_resets_at", "`nested`", "[runners.neon-build]"):
        assert need in text, need
    from runner import config
    t = config.runner_config(config.load_workbench(ROOT / "config" / "workbench.example.toml"), "neon-build")
    assert (t["adapter"], t["model"], t["wrap"][1]) == ("antigravity", "gemini-4-neon-high", "write")
    assert t["wrap"][0].endswith("/scripts/wrap-neon.sh")


def test_the_docs_do_not_claim_that_git_stays_out_of_a_submodule():
    """Review round 3: diff.ignoreSubmodules=all of the shim is only a default (a .gitmodules overrides
    it); the README and the shim's docstring say so, and that the hook denies git in a repo with a gitlink."""
    text = (RUNNER / "README.md").read_text(encoding="utf-8")
    shim = (ROOT / "scripts" / "neon-claude-shim.py").read_text(encoding="utf-8")
    for doc in (text, shim):
        assert "does not recurse into" not in doc and "no recursion into a submodule" not in doc
        assert "a .gitmodules can override it" in doc.replace("`", "").replace("\n", " ")
    assert "only in a repo with no gitlink (a submodule)" in text
    assert "denies git in a repo with a gitlink" in shim.replace("\n# ", " ")


def test_the_shim_docstring_itself_states_the_submodule_rule():
    """Review round 3: the docstring of the shim, not only a comment of its
    code, says that diff.ignoreSubmodules=all is a default that a .gitmodules can override and that the hook
    denies git in a repo with a submodule; it no longer claims that git stays out of a submodule."""
    doc = ast.get_docstring(ast.parse((ROOT / "scripts" / "neon-claude-shim.py").read_text(encoding="utf-8")))
    doc = " ".join(doc.split())
    assert "no recursion into a submodule" not in doc and "does not recurse into" not in doc
    assert "diff.ignoreSubmodules=all as a default only: a .gitmodules can override it" in doc
    assert "denies git in a repo with a submodule" in doc


def test_codex_build_wrap_is_documented():
    """The checks of AC 5."""
    rule2 = (ROOT / "process" / "sandbox.md").read_text(encoding="utf-8").split("2. **Files.**")[1].split("\n3. ")[0]
    rule2 = " ".join(rule2.split())
    assert "scripts/wrap-codex.sh" in rule2 and "own home for builds" in rule2  # its own home
    assert "can read the sign-in" in rule2
    assert "its `AGENTS.md` and `AGENTS.override.md`, are bound read-only" in rule2 and "Its config file" in rule2
    assert "`AGENTS.md` of the work folder steers the CLI" in rule2
    text = (RUNNER / "README.md").read_text(encoding="utf-8")
    for need in ('sandbox = "wrap"', "## codex build", "wrap-codex.sh", "codex-claude-shim.py", "[runners.codex-build]",
                 "codex-build-home", "--dangerously-bypass-approvals-and-sandbox"):
        assert need in text, need
    row = next(x for x in text.splitlines() if x.startswith("| `codex` |"))
    assert "`sandbox` (`read-only` or `workspace-write`; or `wrap`: no `-s`" in row
    from runner import config
    from runner.adapters import codex
    t = config.runner_config(config.load_workbench(ROOT / "config" / "workbench.example.toml"), "codex-build")
    codex.validate("codex-build", t)
    assert (t["adapter"], t["sandbox"], t["wrap"][1]) == ("codex", "wrap", "write")
    assert t["wrap"][0].endswith("/scripts/wrap-codex.sh")


def test_claude_row_names_tools_flags():
    """the claude row and the adapter docstring name the 2 flags and the tools key."""
    from runner.adapters import claude
    row = next(x for x in (RUNNER / "README.md").read_text(encoding="utf-8").splitlines() if x.startswith("| `claude` |"))
    for need in ("--tools", "--disable-slash-commands", "`tools`"):
        assert need in row, need
    for need in ("--tools", "--disable-slash-commands"):
        assert need in claude.__doc__, need
    assert re.search(r"^ +tools = ", claude.__doc__, re.M)  # the line of the key, not allowed_tools
