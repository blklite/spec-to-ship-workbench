"""scripts/wrap-codex.sh, the write wrap of a Codex build step: tests on the argv that it gives bwrap, with
a fake bwrap first on PATH (as tests/test_wrap_neon.py). The sign-in values are made at run time; no test calls a real
codex or reads a real auth file."""

from __future__ import annotations

import json
import os
import random
import shlex
import string
import subprocess
import sys
import time
import uuid

import pytest

from conftest import ROOT

WRAP = ROOT / "scripts" / "wrap-codex.sh"
SHIM = ROOT / "scripts" / "codex-claude-shim.py"
pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="bwrap and stat -c are Linux only")
RO_NAMES = ["config.toml", ".env", "AGENTS.md", "AGENTS.override.md", "skills", "plugins"]
# The fake bwrap: records its argv (NUL-separated), its env and its stdin, then acts by FAKE_STEP.
FAKE_BWRAP = r"""#!/usr/bin/env bash
out="$FAKE_BWRAP_OUT"
printf '%s\0' "$@" > "$out/argv"
env > "$out/env"
cat > "$out/stdin"
case "${FAKE_STEP:-}" in
    sleep) touch "$out/started"; trap 'kill $!; exit 0' TERM; sleep 30 > /dev/null 2>&1 & wait; exit 0 ;;
    clobber) printf '{}\n' > "$FAKE_AUTH"; printf 'a %s b\n' "$FAKE_VALUE" ;;
    print) printf 'a %s b\n' "$FAKE_VALUE"; printf 'x%s;\n' "$FAKE_VALUE" >&2; printf 'plain\n' ;;
esac
exit 7
"""


def rnd(n: int, chars: str = string.ascii_letters + string.digits) -> str:
    return "".join(random.choice(chars) for _ in range(n))


def jwt() -> str:
    return "ey" + "J" + rnd(30) + "." + "ey" + "J" + rnd(40) + "." + rnd(43)


@pytest.fixture
def host(tmp_path):
    """A home with the Codex build home (auth.json), a CLI that links into its package folder, a work folder with
    its step folder, and a fake bwrap first on PATH."""
    home = tmp_path / "home"
    codex_home = home / ".config" / "workbench" / "codex-build-home"
    codex_home.mkdir(parents=True)
    os.chmod(codex_home, 0o700)
    tokens = {"id_token": jwt(), "access_token": jwt(), "refresh_token": "rt" + "_" + rnd(60),
              "account_id": str(uuid.uuid4())}
    auth = codex_home / "auth.json"
    auth.write_text(json.dumps({"OPENAI_API_KEY": None, "tokens": tokens}, indent=2) + "\n", encoding="utf-8")
    os.chmod(auth, 0o600)
    pkg = tmp_path / "pkg" / "codex"
    (pkg / "bin").mkdir(parents=True)
    (pkg / "bin" / "codex.js").write_text("#!/bin/sh\n", encoding="utf-8")
    (pkg / "codex-package.json").write_text("{}\n", encoding="utf-8")
    (home / ".local" / "bin").mkdir(parents=True)
    cli = home / ".local" / "bin" / "codex"
    cli.symlink_to(pkg / "bin" / "codex.js")
    (home / ".ssh").mkdir()
    work = tmp_path / "work" / "7"
    work.mkdir(parents=True)
    step = tmp_path / "work" / "7.step"
    (step / "home").mkdir(parents=True)
    (step / "inputs").mkdir()
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "bwrap").write_text(FAKE_BWRAP, encoding="utf-8")
    os.chmod(fake / "bwrap", 0o755)
    out = tmp_path / "out"
    out.mkdir()
    env = {"HOME": str(home), "PATH": f"{fake}:/usr/bin:/bin", "FAKE_BWRAP_OUT": str(out), "SECRET_OF_HOST": "x"}
    return {"home": home, "codex_home": codex_home, "auth": auth, "tokens": tokens, "cli": cli, "pkg": pkg,
            "work": work, "step": step, "out": out, "env": env}


def cmd(h, *rest):
    return [str(h["cli"]), *(rest or ("exec", "--json", "-C", str(h["work"]), "-m", "m", "-"))]


def wrap(h, *args, mode="write", prompt=b"the prompt\n"):
    return subprocess.run(["bash", str(WRAP), *([mode] if mode else []), *(args or cmd(h))], cwd=h["work"],
                          env=h["env"], input=prompt, capture_output=True)


def argv(h) -> list[str]:
    return (h["out"] / "argv").read_bytes().decode().split("\0")[:-1]


def pairs(a: list[str], flag: str) -> list[tuple[str, str]]:
    return [(a[i + 1], a[i + 2]) for i, x in enumerate(a) if x == flag]


def index(a: list[str], *triple: str) -> int:
    return [i for i in range(len(a) - 2) if tuple(a[i:i + 3]) == triple][0]


# --- AC 1: the write wrap ---

def test_write_mode_binds(host):
    r = wrap(host)
    assert r.returncode == 7, r.stderr  # the exit code of bwrap, that is of the step
    a = argv(host)
    end = a.index("--")
    work, step = str(host["work"]), str(host["step"])
    for flag in ("--unshare-all", "--share-net", "--die-with-parent", "--new-session", "--clearenv"):
        assert flag in a[:end], flag
    assert (work, work) in pairs(a, "--bind") and (work, work) not in pairs(a, "--ro-bind")
    assert {src for src, _ in pairs(a, "--bind")} == {work, step + "/home", str(host["codex_home"])}
    assert (step + "/inputs", step + "/inputs") in pairs(a, "--ro-bind")
    assert "/tmp" in [a[i + 1] for i, x in enumerate(a[:end]) if x == "--tmpfs"]
    last_ro = max(i for i, x in enumerate(a) if x == "--remount-ro" and a[i + 1] == "/")
    assert last_ro > max(i for i, x in enumerate(a[:end]) if x in ("--bind", "--ro-bind", "--ro-bind-try", "--tmpfs",
                                                                   "--symlink"))
    assert a[a.index("--chdir") + 1] == work
    assert a[end + 1:end + 3] == [str(host["pkg"] / "bin" / "codex.js"), "exec"]


def test_the_environment_is_cleared_then_only_named_variables(host):
    assert wrap(host).returncode == 7
    a = argv(host)
    assert a.index("--clearenv") < min(i for i, x in enumerate(a) if x == "--setenv")
    assert dict(pairs(a, "--setenv")) == {
        "PATH": "/wb-codex-bin:/usr/local/bin:/usr/bin:/bin", "HOME": str(host["step"]) + "/home", "TMPDIR": "/tmp",
        "LANG": "C.UTF-8", "WB_CODEX_CLI": str(host["pkg"] / "bin" / "codex.js"), "WB_CODEX_MODEL": "m"}


def test_the_prompt_on_stdin_reaches_the_step(host):
    assert wrap(host, prompt=b"a prompt\n\nwith 'quotes' $HOME\n").returncode == 7
    assert (host["out"] / "stdin").read_bytes() == b"a prompt\n\nwith 'quotes' $HOME\n"


def test_codex_home_writable_with_read_only_parts(host):
    for n in ("config.toml", ".env", "AGENTS.md", "AGENTS.override.md"):
        (host["codex_home"] / n).write_text("x\n", encoding="utf-8")
    for n in ("skills", "plugins"):
        (host["codex_home"] / n).mkdir()
    assert wrap(host).returncode == 7
    a = argv(host)
    home, dot = str(host["codex_home"]), str(host["step"] / "home" / ".codex")
    assert (home, dot) in pairs(a, "--bind")
    i_home = index(a, "--bind", home, dot)
    ro = [(src, dst) for src, dst in pairs(a, "--ro-bind") if dst.startswith(dot + "/")]
    assert sorted(ro) == sorted((home + "/" + n, dot + "/" + n) for n in RO_NAMES)
    assert all(index(a, "--ro-bind", src, dst) > i_home for src, dst in ro)  # on top of the writable bind
    assert not any(dst.startswith(dot + "/") for _, dst in pairs(a, "--bind"))
    assert not any(str(host["auth"]) == src for src, _ in pairs(a, "--ro-bind") + pairs(a, "--bind"))


def test_missing_read_only_parts_are_made_empty_and_bound_read_only(host):
    assert wrap(host).returncode == 7
    for n in ("config.toml", ".env", "AGENTS.md", "AGENTS.override.md"):
        p = host["codex_home"] / n
        assert p.is_file() and p.read_bytes() == b"" and oct(p.stat().st_mode & 0o777) == "0o600", n
    for n in ("skills", "plugins"):
        p = host["codex_home"] / n
        assert p.is_dir() and not any(p.iterdir()) and oct(p.stat().st_mode & 0o777) == "0o700", n
    dot = str(host["step"] / "home" / ".codex")
    assert sorted(dst for _, dst in pairs(argv(host), "--ro-bind") if dst.startswith(dot + "/")) == sorted(
        dot + "/" + n for n in RO_NAMES)


def test_an_existing_read_only_part_keeps_its_content(host):
    (host["codex_home"] / "config.toml").write_text('model = "x"\n', encoding="utf-8")
    assert wrap(host).returncode == 7
    assert (host["codex_home"] / "config.toml").read_text(encoding="utf-8") == 'model = "x"\n'


def test_no_host_config_ssh_state_or_clone(host):
    assert wrap(host).returncode == 7
    a = argv(host)
    work, step, home = str(host["work"]), str(host["step"]), str(host["home"])
    etc = {"/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/passwd", "/etc/group", "/etc/localtime",
           "/etc/ssl", "/etc/ca-certificates", "/etc/alternatives"}
    codex_home = str(host["codex_home"])
    allowed = {"/usr", "/bin", "/sbin", "/lib", "/lib64", str(host["pkg"]), work,
               step + "/home", step + "/inputs", str(SHIM), codex_home} | {codex_home + "/" + n for n in RO_NAMES} | etc
    binds = pairs(a, "--bind") + pairs(a, "--ro-bind") + pairs(a, "--ro-bind-try")
    assert binds and all(src in allowed for src, _ in binds), binds
    for x in a:  # no other path of the host home: ~/.ssh, ~/.config, the state home
        assert not x.startswith(home + "/") or x == codex_home or x.startswith(
            codex_home + "/"), x
    assert not any(x == str(ROOT) or (x.startswith(str(ROOT) + "/") and x != str(SHIM)) for x in a)
    assert all(v not in x for v in host["tokens"].values() for x in a)
    assert not any(v in (host["out"] / "env").read_text() for v in host["tokens"].values())


def test_masks(host):
    work, inputs = host["work"], host["step"] / "inputs"
    for f in ("AGENTS.override.md", "GEMINI.md", "AGENTS.md", "sub/deep/AGENTS.override.md", "sub/AGENTS.md"):
        (work / f).parent.mkdir(parents=True, exist_ok=True)
        (work / f).write_text("x", encoding="utf-8")
    dirs = (".codex", ".gemini", ".agents", "sub/.agent", "sub/deep/_agents", "_agent", "sub/deep/.codex")
    for d in dirs:
        (work / d).mkdir(parents=True)
    (work / ".codex" / "AGENTS.override.md").write_text("x", encoding="utf-8")  # inside a masked folder: no own mask
    (inputs / "AGENTS.override.md").write_text("x", encoding="utf-8")
    assert wrap(host).returncode == 7
    a = argv(host)
    files = sorted(dst for src, dst in pairs(a, "--ro-bind") if src.endswith("/empty"))
    assert files == sorted([str(work / "AGENTS.override.md"), str(work / "GEMINI.md"),
                            str(work / "sub/deep/AGENTS.override.md"), str(inputs / "AGENTS.override.md")])
    assert all(not src.startswith(str(host["work"].parent)) for src, dst in pairs(a, "--ro-bind") if dst in files)
    tmpfs = [a[i + 1] for i, x in enumerate(a) if x == "--tmpfs" and a[i + 1] != "/tmp"]
    assert sorted(tmpfs) == sorted(str(work / d) for d in dirs)
    for t in tmpfs:
        assert a[a.index(t) + 1:a.index(t) + 3] == ["--remount-ro", t]
    assert not any(x.endswith("AGENTS.md") and x.startswith(str(work) + "/") for x in a)  # AGENTS.md stays
    work_bind = index(a, "--bind", str(work), str(work))
    assert work_bind < min(a.index(p) for p in files + tmpfs)  # the masks come after the bind they cover


def test_link_at_masked_name_exits_2(host, tmp_path):
    (host["work"] / "sub").mkdir()
    (host["work"] / "sub" / "AGENTS.override.md").symlink_to(tmp_path / "anything")
    r = wrap(host)
    assert r.returncode == 2 and b"a link with a masked name" in r.stderr
    assert not (host["out"] / "argv").exists()


@pytest.mark.parametrize("case", ["read mode", "no mode", "no cli", "no model", "no codex home", "codex home link",
                                  "codex home 750", "no auth", "auth link", "auth 644", "auth empty",
                                  "config link", "skills link", "agents link", "env link", "config a folder", "plugins a file",
                                  "no package json", "no step folder", "step .codex link"])
def test_a_usage_error_exits_2_and_starts_no_bwrap(host, case, tmp_path):
    mode, args = "write", ()
    ch = host["codex_home"]
    victim = tmp_path / "victim"
    victim.mkdir()
    if case == "read mode":
        mode = "read"
    elif case == "no mode":
        mode = None
    elif case == "no cli":
        args = ("",)
    elif case == "no model":
        args = cmd(host, "exec", "--json", "-")
    elif case == "no codex home":
        host["auth"].unlink()
        ch.rmdir()
    elif case == "codex home link":
        ch.rename(tmp_path / "moved")
        ch.symlink_to(tmp_path / "moved")
    elif case == "codex home 750":
        os.chmod(ch, 0o750)
    elif case == "no auth":
        host["auth"].unlink()
    elif case == "auth link":
        host["auth"].rename(tmp_path / "auth.json")
        host["auth"].symlink_to(tmp_path / "auth.json")
    elif case == "auth 644":
        os.chmod(host["auth"], 0o644)
    elif case == "auth empty":
        host["auth"].write_text("", encoding="utf-8")
    elif case == "config link":
        (ch / "config.toml").symlink_to(victim / "config.toml")
    elif case == "skills link":
        (ch / "skills").symlink_to(victim)
    elif case == "agents link":
        (ch / "AGENTS.md").symlink_to(victim / "AGENTS.md")
    elif case == "env link":
        (ch / ".env").symlink_to(victim / ".env")
    elif case == "config a folder":
        (ch / "config.toml").mkdir()
    elif case == "plugins a file":
        (ch / "plugins").write_text("x", encoding="utf-8")
    elif case == "no package json":
        (host["pkg"] / "codex-package.json").unlink()
    elif case == "no step folder":
        (host["step"] / "inputs").rmdir()
    elif case == "step .codex link":
        (host["step"] / "home" / ".codex").symlink_to(victim)
    r = wrap(host, *args, mode=mode)
    assert r.returncode == 2 and r.stderr.startswith(b"wrap-codex: "), (case, r.stderr)
    assert not (host["out"] / "argv").exists()
    assert not any(v.encode() in r.stderr for v in host["tokens"].values())
    assert not any(victim.iterdir())  # nothing made through a link


def test_each_auth_value_and_token_form_is_redacted_in_stdout_and_stderr(host):
    refreshed = [jwt(), "rt" + "_" + rnd(50, string.ascii_letters + string.digits + "_-.")]  # not in auth.json
    forms = ["sk" + "-" + rnd(40), "sk" + "-proj-" + rnd(30), "AI" + "za" + rnd(35), "ya" + "29." + rnd(40),
             "GOC" + "SPX-" + rnd(24)]
    values = list(host["tokens"].values()) + refreshed + forms  # account_id matches no form: only its value
    host["env"].update(FAKE_STEP="print", FAKE_VALUE=" ".join(values))
    r = wrap(host)
    leaked = [v for v in values if v.encode() in r.stdout + r.stderr]
    assert not leaked, f"{len(leaked)} values are in the output"  # first, and with no value: a failure prints none
    assert r.returncode == 7
    redacted = " ".join(["<redacted>"] * len(values))
    assert r.stdout.splitlines() == [f"a {redacted} b".encode(), b"plain"]
    assert r.stderr.splitlines() == [f"x{redacted};".encode()]


def test_a_short_or_plain_value_is_not_redacted(host):
    host["env"].update(FAKE_STEP="print", FAKE_VALUE="task-" + rnd(40) + " rt_short sk-x")
    r = wrap(host)
    assert r.stdout.splitlines()[0] == ("a " + host["env"]["FAKE_VALUE"] + " b").encode()


def test_a_term_to_the_wrapper_exits_143(host):
    host["env"]["FAKE_STEP"] = "sleep"
    p = subprocess.Popen(["bash", str(WRAP), "write", *cmd(host)], cwd=host["work"], env=host["env"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for _ in range(100):
        if (host["out"] / "started").exists():
            break
        time.sleep(0.05)
    p.terminate()
    p.communicate(timeout=10)
    assert p.returncode == 128 + 15


def test_the_bin_folder_holds_only_the_cli_and_the_shim(host):
    assert wrap(host).returncode == 7
    a = argv(host)
    into_bin = [(flag, src, dst) for flag in ("--bind", "--ro-bind", "--ro-bind-try", "--symlink")
                for src, dst in pairs(a, flag) if dst.startswith("/wb-codex-bin")]
    assert sorted(into_bin) == [("--ro-bind", str(SHIM), "/wb-codex-bin/claude"),
                                ("--symlink", str(host["pkg"] / "bin" / "codex.js"), "/wb-codex-bin/codex")]
    assert not any(x == "/wb-codex-bin" for x in a)


def test_the_model_in_the_long_forms(host):
    assert wrap(host, *cmd(host, "exec", "--model=m2", "-")).returncode == 7
    assert dict(pairs(argv(host), "--setenv"))["WB_CODEX_MODEL"] == "m2"
    assert wrap(host, *cmd(host, "exec", "--model", "m3", "-")).returncode == 7
    assert dict(pairs(argv(host), "--setenv"))["WB_CODEX_MODEL"] == "m3"


def test_the_wrap_is_generic_and_portable():
    for path in (WRAP, SHIM):
        text = path.read_text(encoding="utf-8")
        assert "\r" not in text and "grep -P" not in text and "declare -A" not in text
        assert "/home/" not in text
        assert os.access(path, os.X_OK)


# --- AC 2: the flags, right after exec ---

# a literal list, in this order: a test that read the wrap's list would weaken with it
FEATURES = ["apps", "plugins", "remote_plugin", "browser_use", "browser_use_external", "browser_use_full_cdp_access",
            "browser_annotation_api", "computer_use", "in_app_browser", "image_generation", "view_image",
            "multi_agent", "tool_suggest", "skill_mcp_dependency_install", "skill_search", "hooks", "goals",
            "realtime_conversation", "daemon_auto_start", "in_app_chat", "in_app_dictation",
            "in_app_local_automation", "in_app_updates", "in_app_voice", "plugin_sharing", "workspace_dependencies"]


def test_flags_right_after_exec(host):
    assert len(FEATURES) == 26
    assert wrap(host).returncode == 7
    a = argv(host)
    flags = ["--dangerously-bypass-approvals-and-sandbox", "-c", 'web_search="disabled"']
    flags += [x for f in FEATURES for x in ("--disable", f)]
    assert a[a.index("--") + 1:] == [str(host["pkg"] / "bin" / "codex.js"), "exec", *flags,
                                     "--json", "-C", str(host["work"]), "-m", "m", "-"]


@pytest.mark.parametrize("rest", [("--json", "exec", "-m", "m", "-"), ("-m", "m", "-"), ()])
def test_no_exec_exits_2(host, rest):
    r = wrap(host, str(host["cli"]), *rest)
    assert r.returncode == 2 and b"exec" in r.stderr
    assert not (host["out"] / "argv").exists()


# --- the code review of the builder: 3 repairs ---

def test_the_values_of_auth_json_are_read_before_the_step_can_rewrite_it(host):
    """The step rewrites auth.json as it starts: the values of the file as it was are still redacted."""
    value = host["tokens"]["account_id"]  # matches no token form: only its value catches it
    host["env"].update(FAKE_STEP="clobber", FAKE_AUTH=str(host["auth"]), FAKE_VALUE=value)
    r = wrap(host)
    assert value.encode() not in r.stdout + r.stderr, "the value is in the output"
    assert r.returncode == 7 and r.stdout == b"a <redacted> b\n"


@pytest.mark.parametrize("arg", [("-s", "read-only"), ("-sread-only",), ("--sandbox", "workspace-write"),
                                 ("--sandbox=read-only",)])
def test_a_sandbox_argument_exits_2(host, arg):
    r = wrap(host, *cmd(host, "exec", *arg, "-m", "m", "-"))
    assert r.returncode == 2 and b"the wrap is the sandbox" in r.stderr
    assert not (host["out"] / "argv").exists()


# --- the real path of the CLI, no bind of its link, the features of the ruling ---

RULING = ["daemon_auto_start", "in_app_chat", "in_app_dictation", "in_app_local_automation", "in_app_updates",
          "in_app_voice", "plugin_sharing", "workspace_dependencies"]


def started(h) -> str:
    a = argv(h)
    return a[a.index("--") + 1]


def binds(a: list[str]) -> list[tuple[str, str, str]]:
    return sorted((flag, src, dst) for flag in ("--bind", "--ro-bind", "--ro-bind-try") for src, dst in pairs(a, flag))


def base_binds(h) -> list[tuple[str, str, str]]:
    """The full list of the bound paths of the fixture: the base list without the bind of the link of the CLI."""
    work, step, ch, pkg = str(h["work"]), str(h["step"]), str(h["codex_home"]), str(h["pkg"])
    dot = str(h["step"] / "home" / ".codex")
    out = [("--ro-bind", d, d) for d in ("/bin", "/sbin", "/lib", "/lib64") if not os.path.islink(d) and
           os.path.isdir(d)]
    out += [("--ro-bind", "/usr", "/usr"), ("--ro-bind", pkg, pkg), ("--ro-bind", step + "/inputs", step + "/inputs"),
            ("--bind", work, work), ("--bind", step + "/home", step + "/home"), ("--bind", ch, dot),
            ("--ro-bind", str(SHIM), "/wb-codex-bin/claude")]
    out += [("--ro-bind", ch + "/" + n, dot + "/" + n) for n in RO_NAMES]
    out += [("--ro-bind-try", f, f) for f in ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/passwd",
                                              "/etc/group", "/etc/localtime", "/etc/ssl", "/etc/ca-certificates",
                                              "/etc/alternatives")]
    return sorted(out)


@pytest.mark.parametrize("chain", [False, True])
def test_the_sandbox_uses_the_real_path_of_the_cli(host, chain):
    real = str(host["pkg"] / "bin" / "codex.js")
    if chain:  # a link to a link, outside the package folder too
        mid = host["home"] / ".local" / "lib" / "codex"
        mid.parent.mkdir(parents=True)
        host["cli"].rename(mid)
        host["cli"].symlink_to(mid)
    assert wrap(host).returncode == 7
    a = argv(host)
    end = a.index("--")
    assert a[end + 1:end + 3] == [real, "exec"]
    assert [s for s, d in pairs(a, "--symlink") if d == "/wb-codex-bin/codex"] == [real]
    assert dict(pairs(a, "--setenv"))["WB_CODEX_CLI"] == real


def test_the_bound_paths_are_exactly_the_base_list_without_the_link(host):
    assert wrap(host).returncode == 7
    a = argv(host)
    assert binds(a) == base_binds(host)
    assert not any(str(host["cli"]) in (src, dst) for _, src, dst in binds(a))
    assert not any(src == str(host["pkg"] / "bin" / "codex.js") for _, src, _ in binds(a))
    assert str(host["cli"]) not in a  # no place of the argv, inside the sandbox or a bind


def test_a_cli_given_as_its_real_path(host):
    real = str(host["pkg"] / "bin" / "codex.js")
    r = wrap(host, real, "exec", "-m", "m", "-")
    assert r.returncode == 7, r.stderr
    a = argv(host)
    assert started(host) == real and dict(pairs(a, "--setenv"))["WB_CODEX_CLI"] == real
    assert [s for s, d in pairs(a, "--symlink") if d == "/wb-codex-bin/codex"] == [real]
    assert binds(a) == base_binds(host)


@pytest.mark.parametrize("case", ["no package folder", "dangling link", "link to a folder"])
def test_a_cli_that_the_wrap_refuses_exits_2(host, case, tmp_path):
    host["cli"].unlink()
    if case == "no package folder":  # a file with no codex-package.json 2 levels up
        bare = tmp_path / "bare" / "bin" / "codex"
        bare.parent.mkdir(parents=True)
        bare.write_text("#!/bin/sh\n", encoding="utf-8")
        host["cli"].symlink_to(bare)
    elif case == "dangling link":  # in <pkg>/bin: only the check of a file refuses it
        host["cli"].symlink_to(host["pkg"] / "bin" / "gone")
    else:
        (host["pkg"] / "bin" / "dir").mkdir()
        host["cli"].symlink_to(host["pkg"] / "bin" / "dir")
    r = wrap(host)
    assert r.returncode == 2 and r.stderr.startswith(b"wrap-codex: "), (case, r.stderr)
    assert (b"no codex-package.json" if case == "no package folder" else b"the CLI is not a file") in r.stderr
    assert not (host["out"] / "argv").exists()


@pytest.mark.parametrize("folder", ["plain", "it's"])
def test_the_started_path_is_a_file_in_the_bound_package_bin(host, tmp_path, folder):
    """A fake CLI starts its helper from the folder of the path it was started by, as Codex does with
    codex-code-mode-host: started by the path of the argv, it finds the helper. The marker of the helper also works
    in a folder with an apostrophe."""
    bin_ = host["pkg"] / "bin"
    (tmp_path / folder).mkdir()
    mark = tmp_path / folder / "helper-ran"
    (bin_ / "codex.js").write_text('#!/bin/sh\nexec "$(dirname -- "$0")/codex-code-mode-host"\n', encoding="utf-8")
    (bin_ / "codex-code-mode-host").write_text(f"#!/bin/sh\n: > {shlex.quote(str(mark))}\n", encoding="utf-8")
    for f in ("codex.js", "codex-code-mode-host"):
        os.chmod(bin_ / f, 0o755)
    assert wrap(host).returncode == 7
    a = argv(host)
    path = started(host)
    assert os.path.isfile(path) and not os.path.islink(path) and os.path.dirname(path) == str(bin_)
    assert ("--ro-bind", str(host["pkg"]), str(host["pkg"])) in binds(a)
    assert subprocess.run([path], capture_output=True).returncode == 0 and mark.exists()


def test_the_features_of_the_ruling_come_last_in_its_order(host):
    assert FEATURES[-8:] == RULING and "code_mode_host" not in FEATURES
    assert wrap(host).returncode == 7
    a = argv(host)
    assert "code_mode_host" not in a
    disabled = [a[i + 1] for i, x in enumerate(a) if x == "--disable"]
    assert disabled == FEATURES and disabled[-8:] == RULING


def test_the_runner_readme_names_each_feature_in_the_order_of_the_wrap():
    text = (ROOT / "runner" / "README.md").read_text(encoding="utf-8")
    assert "(" + ", ".join(f"`{f}`" for f in FEATURES) + ")" in text
    assert "code_mode_host" not in text


@pytest.mark.parametrize("parent", ["work", "step home"])
def test_a_package_inside_a_writable_bind_is_bound_read_only_after_it(host, parent):
    """The CLI links from outside the work folder into a package folder beneath a writable bind: the read-only bind
    of the package comes after each writable bind, so none covers it, and before the masks."""
    under = host["work"] if parent == "work" else host["step"] / "home"
    pkg = under / "node_modules" / "codex"
    (pkg / "bin").mkdir(parents=True)
    (pkg / "bin" / "codex.js").write_text("#!/bin/sh\n", encoding="utf-8")
    (pkg / "codex-package.json").write_text("{}\n", encoding="utf-8")
    host["cli"].unlink()
    host["cli"].symlink_to(pkg / "bin" / "codex.js")
    (host["work"] / "AGENTS.override.md").write_text("x", encoding="utf-8")
    assert wrap(host).returncode == 7
    a = argv(host)
    assert started(host) == str(pkg / "bin" / "codex.js")
    i_pkg = index(a, "--ro-bind", str(pkg), str(pkg))
    writable = [i for i, x in enumerate(a[:a.index("--")]) if x == "--bind"]
    assert len(writable) == 3 and i_pkg > max(writable)
    assert not any(src == str(pkg) for src, _ in pairs(a, "--bind"))
    assert i_pkg < index(a, "--ro-bind", next(s for s, _ in pairs(a, "--ro-bind") if s.endswith("/empty")),
                         str(host["work"] / "AGENTS.override.md"))
