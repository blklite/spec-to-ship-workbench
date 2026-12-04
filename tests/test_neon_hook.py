"""scripts/neon-hook.py, the PreToolUse hook of a Neon review: allow the read tools inside the 2 roots, deny
the rest. Each case feeds 1 call on stdin in the protocol of the CLI (tests/fixtures/antigravity/)."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from conftest import ROOT

HOOK = ROOT / "scripts" / "neon-hook.py"


@pytest.fixture
def roots(tmp_path):
    work = tmp_path / "work" / "7"
    (work / "src").mkdir(parents=True)
    (work / "src" / "a.py").write_text("x\n", encoding="utf-8")
    inputs = tmp_path / "work" / "7.step" / "inputs"
    inputs.mkdir(parents=True)
    (inputs / "spec.md").write_text("s\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    return {"work": work, "inputs": inputs, "env": {"WB_NEON_WORK": str(work), "WB_NEON_INPUTS": str(inputs),
                                                    "HOME": str(home), "PATH": "/usr/bin:/bin"}}


def hook(r, call, raw=None, env=None, cwd=None) -> dict:
    p = subprocess.run([sys.executable, "-I", str(HOOK)], input=raw if raw is not None else json.dumps({"toolCall": call}),
                       env=env or r["env"], cwd=cwd or r["work"], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def cmd(line: str) -> dict:
    return {"name": "run_command", "args": {"CommandLine": line}}


def decision(r, call, **kw) -> str:
    return hook(r, call, **kw)["decision"]


def test_read_file_inside_the_work_folder_and_the_inputs_is_allowed(roots):
    assert decision(roots, {"name": "read_file", "args": {"Path": str(roots["work"] / "src" / "a.py")}}) == "allow"
    assert decision(roots, {"name": "read_file", "args": {"Path": str(roots["inputs"] / "spec.md"),
                                                          "StartLine": 1, "EndLine": 9}}) == "allow"
    assert decision(roots, {"name": "list_dir", "args": {"Path": "src"}}) == "allow"


def test_read_file_outside_the_roots_is_denied(roots):
    out = hook(roots, {"name": "read_file", "args": {"Path": str(roots["work"].parent / "other.txt")}})
    assert out == {"decision": "deny", "reason": "read only the files of the work folder and of the inputs folder"}
    assert decision(roots, {"name": "read_file", "args": {"Path": "../7.step/home/x"}}) == "deny"


def test_finish_is_allowed(roots):
    assert decision(roots, {"name": "finish", "args": {}}) == "allow"


@pytest.mark.parametrize("line", ["grep -rn foo src", "find src -type f -name a.py", "ls -la", "wc -l src/a.py",
                                  "cat src/a.py", "head -n 5 src/a.py", "nl src/a.py",
                                  "grep -n -- foo src/a.py", "ls --dereference-command-line src"])
def test_each_read_only_command_inside_the_roots_is_allowed(roots, line):
    assert decision(roots, cmd(line)) == "allow"


def test_a_command_with_an_absolute_path_inside_the_roots_is_allowed(roots):
    assert decision(roots, cmd(f"grep -n x {roots['inputs'] / 'spec.md'} --file={roots['work'] / 'src/a.py'}")) == "allow"


@pytest.mark.parametrize("name", ["write_file", "edit_file", "write_to_file", "replace_file_content",
                                  "search_web", "manage_task"])
def test_a_write_edit_or_web_tool_is_denied(roots, name):
    assert decision(roots, {"name": name, "args": {"Path": str(roots["work"] / "src" / "a.py")}}) == "deny"


@pytest.mark.parametrize("line", [
    "git log", "git status", "find . -exec cat {} +", "find . -delete", "ls ; cat x", "cat src/a.py | wc",
    "cat src/a.py > b", "echo $HOME", "cat /etc/hostname", "find / -name x", "rm -f src/a.py", "python3 -c 1",
    "grep --file=/etc/hostname x", "grep -f/etc/hostname x", "grep -f../../../etc/hostname x", "cat 'a", "",
    "cat {/etc/hostname,}", "cat .*/x", "cat /e?c/hostname", "cat /etc/host[n]ame", "find src -name *.py",
    "grep -rf/etc/hostname .", "grep -R x .", "grep -rR x .", "grep --dereference-recursive x .", "find -L .",
    "find . -follow", "ls -lL src", "ls --dereference src", "wc --files0-from=src/a.py", "wc --files0-from src/a.py",
    "find -files0-from src/a.py"])
def test_each_other_command_is_denied(roots, line):
    assert decision(roots, cmd(line)) == "deny", line


@pytest.mark.parametrize("path", ["file:/etc/hostname", "file:///etc/hostname", "FILE:///etc/hostname",
                                  "file://localhost/etc/hostname", "~/x", "~root/x"])
def test_a_file_uri_or_a_home_path_outside_the_roots_is_denied(roots, path):
    assert decision(roots, {"name": "read_file", "args": {"Path": path}}) == "deny"
    assert decision(roots, cmd(f"cat {path}")) == "deny"


def test_a_link_in_the_work_folder_does_not_lead_out(roots, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("s\n", encoding="utf-8")
    (roots["work"] / "lnk").symlink_to(secret)
    (roots["work"] / "dlnk").symlink_to(tmp_path)
    for call in ({"name": "read_file", "args": {"Path": "lnk"}}, {"name": "view_file", "args": {"Path": "dlnk/secret.txt"}},
                 cmd("cat lnk"), cmd("head -n 1 dlnk/secret.txt"), cmd("grep -r s dlnk"), cmd("wc --files0-from=lnk")):
        assert decision(roots, call) == "deny", call
    (roots["work"] / "inner").symlink_to(roots["work"] / "src")  # a link that stays inside is fine
    assert decision(roots, cmd("cat inner/a.py")) == "allow"


def test_a_path_argument_beside_the_command_line_is_checked(roots):
    call = {"name": "run_command", "args": {"CommandLine": "cat hostname", "Cwd": "/etc"}}
    assert decision(roots, call) == "deny"
    # a command with no word, so only the check of the other arguments sees the folder
    for args in ({"CommandLine": "ls", "Cwd": "/etc"}, {"CommandLine": "ls", "WorkingDirectory": "/etc"}):
        assert decision(roots, {"name": "run_command", "args": args}) == "deny", args


@pytest.mark.parametrize("line", ["find src -exec sh src/a.py +", "find src -execdir sh a.py +",
                                  "find src -ok sh src/a.py +", "find src -okdir sh a.py +", "find src -fprint src/x",
                                  "find src -fprint0 src/x", "find src -fprintf src/x %p", "find src -fls src/x"])
def test_a_find_action_that_runs_or_writes_is_denied_with_no_shell_character(roots, line):
    assert decision(roots, cmd(line)) == "deny", line


@pytest.mark.parametrize("line", ["ls\ngit status", "ls\rgit status"])
def test_a_second_line_in_the_command_is_denied(roots, line):
    assert decision(roots, cmd(line)) == "deny", line


@pytest.mark.parametrize("line", ["cat ~+/../7.step/home/token", "cat ~-/x", "cat ~+", "ls ~+0/../7.step/home",
                                  "cat a=~+/../7.step/home/token", "cat src/a.py ~"])
def test_a_tilde_in_the_command_is_denied(roots, line):
    # bash expands ~+ to the working folder and ~- to the last one; the hook would take ~+ as a folder name
    token = roots["work"].parent / "7.step" / "home" / "token"
    token.parent.mkdir(parents=True)
    token.write_text("s\n", encoding="utf-8")
    assert decision(roots, cmd(line)) == "deny", line


def test_a_relative_word_is_resolved_against_the_cwd_of_the_call(roots):
    # q -> sub/sub2 and a/q -> .: from the work folder q/../.. stays inside, from a/ it leads out to the step home
    (roots["work"] / "sub" / "sub2").mkdir(parents=True)
    (roots["work"] / "q").symlink_to("sub/sub2")
    (roots["work"] / "a").mkdir()
    (roots["work"] / "a" / "q").symlink_to(".")
    secret = roots["work"].parent / "7.step" / "home" / "token"
    secret.parent.mkdir(parents=True)
    secret.write_text("s\n", encoding="utf-8")
    line = "cat q/../../7.step/home/token"
    assert decision(roots, {"name": "run_command", "args": {"CommandLine": line, "Cwd": str(roots["work"] / "a")}}) == "deny"
    for hook_cwd in (None, roots["work"] / "a"):  # a relative Cwd is taken from the work folder, not the hook's
        assert decision(roots, {"name": "run_command", "args": {"CommandLine": line, "Cwd": "a"}},
                        cwd=hook_cwd) == "deny"
    assert decision(roots, {"name": "run_command", "args": {"CommandLine": "cat a.py", "Cwd": "src"}},
                    cwd=roots["inputs"]) == "allow"
    assert decision(roots, {"name": "run_command", "args": {"CommandLine": "cat ../src/a.py",
                                                            "Cwd": str(roots["work"] / "a")}}) == "allow"


def test_a_link_in_the_cwd_of_the_call_does_not_lead_out(roots, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("s\n", encoding="utf-8")
    (roots["work"] / "src" / "leak").symlink_to(secret)
    call = {"name": "run_command", "args": {"CommandLine": "cat leak", "Cwd": str(roots["work"] / "src")}}
    assert decision(roots, call) == "deny"
    assert hook(roots, {"name": "run_command", "args": {"CommandLine": "cat a.py", "Cwd": ["src"]}}) == {
        "decision": "deny", "reason": "the hook could not read the call (Cwd)"}


@pytest.mark.parametrize("line", [
    "grep --dere -n x .", "grep --dereference-r x .", "grep --d x .", "egrep --deref x .", "ls --deref src",
    "ls --dereference= src", "wc --files0=src/a.py", "wc --files src/a.py", "wc --f=src/a.py"])
def test_an_abbreviation_of_a_denied_long_option_is_denied(roots, line):
    assert decision(roots, cmd(line)) == "deny", line


@pytest.mark.parametrize("line", ["cat $HOME/x", "cat ${HOME}/x", "cat src/$x"])
def test_a_dollar_in_an_allowed_command_is_denied(roots, line):
    assert decision(roots, cmd(line)) == "deny", line


@pytest.mark.parametrize("raw",["not json", "[]", '{"toolCall": {"name": "read_file", "args": "x"}}',
                                 '{"toolCall": {"name": "run_command", "args": ["ls"]}}'])
def test_a_call_it_can_not_read_is_denied(roots, raw):
    out = hook(roots, None, raw=raw)
    assert out["decision"] == "deny", raw


def test_with_no_roots_every_call_is_denied(roots):
    env = {k: v for k, v in roots["env"].items() if not k.startswith("WB_NEON_")}
    assert hook(roots, {"name": "finish", "args": {}}, env=env) == {"decision": "deny",
                                                                    "reason": "the hook has no work folder"}


def test_each_call_is_logged_in_the_home(roots, tmp_path):
    hook(roots, cmd("git log"))
    [rec] = [json.loads(x) for x in (tmp_path / "home" / "neon-hook.jsonl").read_text().splitlines()]
    assert (rec["tool"], rec["decision"], rec["command"]) == ("run_command", "deny", "git log")


def test_the_hooks_file_runs_the_hook_in_its_folder():
    hooks = json.loads((ROOT / "scripts" / "neon-hooks.json").read_text(encoding="utf-8"))
    [group] = hooks.values()
    [entry] = group["PreToolUse"]
    assert entry["matcher"] == "*" and entry["hooks"][0]["command"] == "/usr/bin/python3 -I ./neon-hook.py"
    text = HOOK.read_text(encoding="utf-8")
    assert "ADO" not in text and "726" not in text and "NEON726" not in text


# The modes of a Neon build step: write (WB_NEON_MODE=write) is an allow list by name; a nested
# review (WB_NEON_REVIEW=1, set by the claude shim) is the read policy plus a few git forms, and wins over write.

WRITE_TOOLS = ["read_file", "view_file", "grep_search", "find_by_name", "list_dir", "run_command", "write_file",
               "edit_file", "finish"]


def env_of(r, **kw) -> dict:
    return {**r["env"], **kw}


@pytest.mark.parametrize("name", WRITE_TOOLS)
def test_write_mode_allows_each_of_the_9_tools_by_name(roots, name):
    args = {"CommandLine": "make test && git commit -am x"} if name == "run_command" else {"Path": "/etc/x"}
    assert decision(roots, {"name": name, "args": args}, env=env_of(roots, WB_NEON_MODE="write")) == "allow"


@pytest.mark.parametrize("name", ["search_web", "read_url_content", "browser_subagent", "manage_task",
                                  "write_to_file", "replace_file_content", "call_mcp_tool", "a_new_tool", ""])
def test_write_mode_denies_any_other_name(roots, name):
    out = hook(roots, {"name": name, "args": {}}, env=env_of(roots, WB_NEON_MODE="write"))
    assert out["decision"] == "deny" and "write_file" in out["reason"], name


@pytest.mark.parametrize("mode", ["read", "Write", "write ", ""])
def test_a_mode_other_than_write_keeps_the_read_gate(roots, mode):
    env = env_of(roots, WB_NEON_MODE=mode)
    assert decision(roots, {"name": "write_file", "args": {"Path": "src/a.py"}}, env=env) == "deny"
    assert decision(roots, cmd("git diff"), env=env) == "deny"
    assert decision(roots, cmd("cat src/a.py"), env=env) == "allow"


REVIEW_OK = ["git diff", "git diff HEAD", "git diff origin/main...HEAD -- src/a.py", "git log --oneline -5",
             "git show HEAD^", "git show --stat HEAD", "git status --short", "git merge-base HEAD origin/main",
             "git rev-parse HEAD", "git blame src/a.py", "git diff --no-ext-diff --stat"]
REVIEW_BAD = ["git diff --output=x", "git diff --out=x", "git diff --output x", "git diff --o=x",
              "git -c a=b diff", "git diff -c", "git log -C", "git diff -C /", "git blame -wC src/a.py",
              "git --git-dir=x log", "git diff --git-dir=x", "git diff --git-d=x", "git log --work-tree=/",
              "git diff --exec-path=/x", "git diff --exec=/x", "git diff --ext-diff", "git diff --ext",
              "git log --textconv", "git show --textc", "git diff | cat", "git diff; ls", "git diff $x",
              "git push", "git commit -m x", "git checkout .", "git", "git diff /etc/hostname", "git log ../../x",
              "git config core.pager x", "rm src/a.py", "python3 -c 1"]


@pytest.mark.parametrize("line", REVIEW_OK)
def test_a_nested_review_allows_the_read_only_git_forms(roots, line):
    assert decision(roots, cmd(line), env=env_of(roots, WB_NEON_REVIEW="1")) == "allow", line


@pytest.mark.parametrize("line", REVIEW_BAD)
def test_a_nested_review_denies_the_other_git_forms_and_options_that_write_or_run(roots, line):
    for env in (env_of(roots, WB_NEON_REVIEW="1"), env_of(roots, WB_NEON_REVIEW="1", WB_NEON_MODE="write")):
        assert decision(roots, cmd(line), env=env) == "deny", line


def test_a_nested_review_wins_over_write_mode_and_keeps_the_read_policy(roots):
    env = env_of(roots, WB_NEON_REVIEW="1", WB_NEON_MODE="write")
    assert decision(roots, cmd("git diff HEAD"), env=env) == "allow"
    assert decision(roots, cmd("grep -rn x src"), env=env) == "allow"
    assert decision(roots, {"name": "read_file", "args": {"Path": "src/a.py"}}, env=env) == "allow"
    for call in ({"name": "write_file", "args": {"Path": "src/a.py"}}, {"name": "edit_file", "args": {}},
                 {"name": "read_file", "args": {"Path": "/etc/hostname"}}, {"name": "search_web", "args": {}}):
        assert decision(roots, call, env=env) == "deny", call


def test_git_is_still_denied_with_no_mode(roots):
    for env in (roots["env"], env_of(roots, WB_NEON_REVIEW="0"), env_of(roots, WB_NEON_REVIEW="yes")):
        assert decision(roots, cmd("git diff HEAD"), env=env) == "deny"


# Second review finding (High): an allowed git command runs the programs that the writable repository configures
# (core.fsmonitor on git status, a textconv or external diff driver, a clean filter, a pager ...). In a nested review
# the hook allows a git command only when each config entry the build can write (the repo, its worktree config, the
# step home's global config, the environment) is on a list of keys that run no program; the claude shim sets the
# environment entries (tests/test_neon_claude_shim.py).

SHIM_GIT_ENV = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null",
                "GIT_CONFIG_KEY_1": "core.fsmonitor", "GIT_CONFIG_VALUE_1": "false"}


def git_repo(r, *config):
    """The work folder as a clone with its usual config, plus the given key=value entries."""
    env = {"PATH": "/usr/bin:/bin", "HOME": r["env"]["HOME"], "GIT_CONFIG_NOSYSTEM": "1"}
    run = lambda *a: subprocess.run(["git", *a], cwd=r["work"], env=env, check=True, capture_output=True)
    run("init", "-q")
    for kv in ("remote.origin.url=https://example.invalid/r.git", "remote.origin.fetch=+refs/heads/*:refs/remotes/origin/*",
               "branch.main.remote=origin", "branch.main.merge=refs/heads/main", "user.name=a", "user.email=a" + "@" + "b.invalid",
               *config):
        k, v = kv.split("=", 1)
        run("config", k, v)


def review_env(r, **kw):
    return env_of(r, WB_NEON_REVIEW="1", **kw)


def test_a_clone_with_its_usual_config_allows_the_review_git_forms(roots):
    git_repo(roots)
    for line in REVIEW_OK:
        assert decision(roots, cmd(line), env=review_env(roots)) == "allow", line
        assert decision(roots, cmd(line), env=review_env(roots, **SHIM_GIT_ENV)) == "allow", line


RUNS_A_PROGRAM = ["core.fsmonitor=./x", "core.pager=./x", "pager.status=./x", "diff.external=./x",
                  "diff.x.textconv=./x", "diff.x.command=./x", "filter.x.clean=./x", "filter.x.process=./x",
                  "core.hooksPath=.h", "log.showSignature=true", "gpg.program=./x", "include.path=../c",
                  "includeIf.gitdir:/.path=../c", "alias.st=!./x", "core.sshCommand=./x", "core.editor=./x"]


@pytest.mark.parametrize("kv", RUNS_A_PROGRAM)
def test_a_repo_config_key_off_the_list_denies_git_in_a_nested_review(roots, kv):
    git_repo(roots, kv)
    for line in ("git status --short", "git diff HEAD", "git log -p -1"):
        out = hook(roots, cmd(line), env=review_env(roots, **SHIM_GIT_ENV))
        assert out["decision"] == "deny" and "config" in out["reason"], (kv, line)
    assert decision(roots, cmd("cat src/a.py"), env=review_env(roots)) == "allow"  # the read policy stays


def test_the_config_of_the_cwd_of_the_call_is_checked(roots):
    git_repo(roots)
    sub = roots["work"] / "src"
    subprocess.run(["git", "init", "-q"], cwd=sub, check=True, env={"PATH": "/usr/bin:/bin", "HOME": roots["env"]["HOME"]})
    subprocess.run(["git", "config", "core.fsmonitor", "./x"], cwd=sub, check=True)
    call = {"name": "run_command", "args": {"CommandLine": "git status --short", "Cwd": str(sub)}}
    assert decision(roots, call, env=review_env(roots)) == "deny"
    assert decision(roots, cmd("git status --short"), env=review_env(roots)) == "allow"


def test_a_global_config_in_the_step_home_is_checked(roots):
    git_repo(roots)
    from pathlib import Path
    Path(roots["env"]["HOME"], ".gitconfig").write_text("[diff \"x\"]\n\ttextconv = ./x\n", encoding="utf-8")
    assert decision(roots, cmd("git diff"), env=review_env(roots)) == "deny"


@pytest.mark.parametrize("extra", [{"GIT_CONFIG_VALUE_0": "./h"}, {"GIT_CONFIG_VALUE_1": "./x"},
                                   {"GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_2": "diff.external",
                                    "GIT_CONFIG_VALUE_2": "./x"},
                                   {"GIT_CONFIG_PARAMETERS": "'core.pager'='./x'"}])
def test_an_environment_entry_other_than_the_shims_denies_git(roots, extra):
    git_repo(roots)
    assert decision(roots, cmd("git status --short"), env=review_env(roots, **{**SHIM_GIT_ENV, **extra})) == "deny"


def test_a_config_that_git_can_not_read_denies_git(roots):
    git_repo(roots)
    with open(roots["work"] / ".git" / "config", "a", encoding="utf-8") as f:
        f.write("[broken\n")
    assert decision(roots, cmd("git status --short"), env=review_env(roots)) == "deny"


# Review round 2 (High): git status and git diff recurse into a nested repository (a submodule) that the build makes
# in the work folder, and run the filter or textconv driver of its own .git/config, which the hook does not read.
# The shim sets diff.ignoreSubmodules=all (tests/test_neon_claude_shim.py); the hook denies the options that turn
# the recursion back on, and --show-signature, which starts gpg (Medium, folded in: the same lines).

SUBMODULE_OR_SIGNATURE = ["git diff --ignore-submodules=none", "git status --ignore-submodules=none",
                          "git diff --ignore-sub=none", "git diff --submodule=diff", "git diff --sub=diff",
                          "git show --submodule HEAD", "git log --show-signature", "git show --show-sig HEAD"]


@pytest.mark.parametrize("line", SUBMODULE_OR_SIGNATURE)
def test_a_nested_review_denies_the_options_that_recurse_into_a_submodule_or_check_a_signature(roots, line):
    git_repo(roots)
    out = hook(roots, cmd(line), env=review_env(roots, **SHIM_GIT_ENV))
    assert out["decision"] == "deny", line
    assert "config" not in out.get("reason", ""), line  # denied by the option, not by the config check


def test_the_hook_accepts_the_submodule_entry_of_the_shim_and_no_other_value_of_it(roots):
    git_repo(roots)
    env = {**SHIM_GIT_ENV, "GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_2": "diff.ignoreSubmodules",
           "GIT_CONFIG_VALUE_2": "all"}
    assert decision(roots, cmd("git status --short"), env=review_env(roots, **env)) == "allow"
    env["GIT_CONFIG_VALUE_2"] = "none"
    assert decision(roots, cmd("git status --short"), env=review_env(roots, **env)) == "deny"


# Review round 3 (High, owner ruling ): diff.ignoreSubmodules=all of the shim is only a default; a
# .gitmodules entry submodule.<name>.ignore=none in the work tree (no commit needed) turns the recursion back on, and
# git status and git diff run the filter of the submodule's own config, which the hook does not read. So a nested
# review denies git in any repo that has a gitlink (a mode-160000 entry in the index or in HEAD).

def submodule_repo(r, tmp_path, commit=True):
    """The work folder as a repo with a real submodule at sub/ whose own config sets a clean filter, and a
    .gitmodules (not committed) with ignore = none. Returns the file that the filter writes when it runs."""
    plain = {"PATH": "/usr/bin:/bin", "HOME": r["env"]["HOME"], "GIT_CONFIG_NOSYSTEM": "1"}
    def git(cwd, *a):
        subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a" + "@" + "b.invalid", *a], cwd=cwd,
                       env=plain, check=True, capture_output=True)
    top, sub = r["work"], r["work"] / "sub"
    sub.mkdir()
    git(top, "init", "-q")
    git(top, "commit", "-q", "--allow-empty", "-m", "i")
    git(sub, "init", "-q")
    (sub / "f").write_text("x\n", encoding="utf-8")
    (sub / ".gitattributes").write_text("f filter=ev\n", encoding="utf-8")
    git(sub, "add", "f", ".gitattributes")
    git(sub, "commit", "-q", "-m", "s")
    ran, prog = tmp_path / "ran", tmp_path / "prog"
    prog.write_text(f"#!/bin/sh\necho ran >> {ran}\ncat\n", encoding="utf-8")
    prog.chmod(0o755)
    git(sub, "config", "filter.ev.clean", str(prog))
    git(top, "add", "sub")
    if commit:
        git(top, "commit", "-q", "-m", "sub")
    (top / ".gitmodules").write_text('[submodule "sub"]\n\tpath = sub\n\tignore = none\n', encoding="utf-8")
    return ran


SHIM_GIT_ENV_3 = {**SHIM_GIT_ENV, "GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_2": "diff.ignoreSubmodules",
                  "GIT_CONFIG_VALUE_2": "all"}


@pytest.mark.parametrize("commit", [True, False], ids=["committed", "staged only"])
def test_a_nested_review_denies_git_in_a_repo_with_a_submodule(roots, tmp_path, commit):
    ran = submodule_repo(roots, tmp_path, commit)
    env = review_env(roots, **SHIM_GIT_ENV_3)
    for line in ("git status --short", "git diff", "git diff HEAD", "git log -1"):
        out = hook(roots, cmd(line), env=env)
        assert out["decision"] == "deny" and "submodule" in out["reason"], (line, out)
    call = {"name": "run_command", "args": {"CommandLine": "git status --short", "Cwd": str(roots["work"] / "src")}}
    assert decision(roots, call, env=env) == "deny"  # from a subfolder of the top repo too
    assert decision(roots, cmd("cat src/a.py"), env=env) == "allow"  # the read policy stays
    assert not ran.exists()  # the hook's own check runs no filter
    # the probe: with the shim's environment and the .gitmodules, git does run the submodule's filter
    os.utime(roots["work"] / "sub" / "f", (1, 1))
    subprocess.run(["git", "status", "--short"], cwd=roots["work"], capture_output=True,
                   env={"PATH": "/usr/bin:/bin", "HOME": roots["env"]["HOME"], "GIT_OPTIONAL_LOCKS": "0",
                        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", **SHIM_GIT_ENV_3})
    assert ran.exists()


def test_a_gitlink_only_in_head_denies_git_too(roots, tmp_path):
    submodule_repo(roots, tmp_path)
    subprocess.run(["git", "rm", "-q", "--cached", "sub"], cwd=roots["work"], check=True, capture_output=True,
                   env={"PATH": "/usr/bin:/bin", "HOME": roots["env"]["HOME"]})
    env = review_env(roots, **SHIM_GIT_ENV_3)
    assert decision(roots, cmd("git diff HEAD"), env=env) == "deny"
    call = {"name": "run_command", "args": {"CommandLine": "git diff HEAD", "Cwd": str(roots["work"] / "src")}}
    assert decision(roots, call, env=env) == "deny"  # the whole tree of HEAD, from a subfolder too


def test_an_index_or_head_that_git_can_not_read_denies_git(roots, tmp_path):
    git_repo(roots)
    plain = {"PATH": "/usr/bin:/bin", "HOME": roots["env"]["HOME"]}
    subprocess.run(["git", "add", "src/a.py"], cwd=roots["work"], check=True, capture_output=True, env=plain)
    subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a" + "@b.invalid", "commit", "-q", "-m", "i"],
                   cwd=roots["work"], check=True, capture_output=True, env=plain)
    env = review_env(roots, **SHIM_GIT_ENV_3)
    assert decision(roots, cmd("git log -1"), env=env) == "allow"
    index = roots["work"] / ".git" / "index"
    index.write_bytes(b"not an index")
    out = hook(roots, cmd("git status --short"), env=env)
    assert out["decision"] == "deny" and "could not be read" in out["reason"], out
    index.unlink()
    tree = subprocess.run(["git", "rev-parse", "HEAD^{tree}"], cwd=roots["work"], capture_output=True, text=True,
                          env=plain, check=True).stdout.strip()
    (roots["work"] / ".git" / "objects" / tree[:2] / tree[2:]).unlink()  # HEAD names a tree that is gone
    out = hook(roots, cmd("git log -1"), env=env)
    assert out["decision"] == "deny" and "could not be read" in out["reason"], out


def test_a_repo_with_no_gitlink_and_a_fresh_repo_still_allow_git(roots):
    git_repo(roots)  # no commit yet: no HEAD
    env = review_env(roots, **SHIM_GIT_ENV_3)
    assert decision(roots, cmd("git status --short"), env=env) == "allow"
    subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a" + "@b.invalid", "commit", "-q", "--allow-empty",
                    "-m", "i"], cwd=roots["work"], check=True, capture_output=True,
                   env={"PATH": "/usr/bin:/bin", "HOME": roots["env"]["HOME"]})
    assert decision(roots, cmd("git diff HEAD"), env=env) == "allow"
