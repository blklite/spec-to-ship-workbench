"""scripts/wrap-neon.sh, the read-only wrap of a Neon review step: tests on the argv that it gives bwrap, with a fake
bwrap first on PATH (as tests/test_wrap_step.py). The sign-in values are made at run time."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import shutil
import time
import uuid

import pytest

from conftest import ROOT

WRAP = ROOT / "scripts" / "wrap-neon.sh"
HOOKS = r"/tmp/tmp\.[A-Za-z0-9]+/hooks"  # the hook folder in the wrap's temporary folder
SHIM_COPY = r"/tmp/tmp\.[A-Za-z0-9]+/claude"  # the shim's copy in the wrap's temporary folder
FILES = [line for line in (ROOT / "tests" / "fixtures" / "antigravity" / "sign-in-files.txt").read_text(
    encoding="utf-8").splitlines() if line and not line.startswith("#")]
pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="bwrap and stat -c are Linux only")
# The fake bwrap: records its argv (NUL-separated), its env and each sign-in copy in the step home (mode and
# content), then acts by FAKE_STEP.
FAKE_BWRAP = r"""#!/usr/bin/env bash
out="$FAKE_BWRAP_OUT"
printf '%s\0' "$@" > "$out/argv"
env > "$out/env"
for f in $FAKE_COPIES; do
    [ -f "$f" ] && stat -c %a "$f" >> "$out/copy-modes" && cat "$f" > "$out/copy-$(basename "$f")"
done
case "${FAKE_STEP:-}" in
    sleep) touch "$out/started"; trap 'kill $!; exit 0' TERM; sleep 30 > /dev/null 2>&1 & wait; exit 0 ;;
    print) for f in $FAKE_COPIES; do printf 'a %s b\n' "$(cat "$f")"; printf 'x%sy\n' "$(cat "$f")" >&2; done
           printf 'token=%s;\n' "$FAKE_VALUE"; printf 'plain\n' ;;
    refresh) for f in $FAKE_COPIES; do echo new > "${f%/*}/refreshed"; done ;;
    parent) d="${FAKE_COPIES%% *}"; d="${d%/*}"; d="${d%/*}"; rm -r "$d"; ln -s "$FAKE_VICTIM" "$d" ;;
    link)  d="${FAKE_COPIES%% *}"; d="${d%/*}"; rm -r "$d"; ln -s "$FAKE_VICTIM" "$d" ;;
esac
exit 7
"""


def sign_in_value() -> str:
    return "wbneon" + uuid.uuid4().hex + uuid.uuid4().hex


@pytest.fixture
def host(tmp_path):
    return make_host(tmp_path)


def make_host(tmp_path):
    """A home with the 2 sign-in files, a CLI that links into its package folder, a work folder with its step
    folder, and a fake bwrap first on PATH."""
    home = tmp_path / "home"
    sign_in = home / ".config" / "workbench" / "antigravity-home"
    token = sign_in_value()
    nested = sign_in_value()
    contents = [token + "\n", json.dumps({"scope": "short", "user": {"refresh": nested}}, indent=1) + "\n"]
    for rel, text in zip(FILES, contents):
        (sign_in / rel).parent.mkdir(parents=True, exist_ok=True)
        (sign_in / rel).write_text(text, encoding="utf-8")
        os.chmod(sign_in / rel, 0o600)
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "agy-1.5").write_text("#!/bin/sh\n", encoding="utf-8")
    (home / ".local" / "bin").mkdir(parents=True)
    cli = home / ".local" / "bin" / "agy"
    cli.symlink_to(pkg / "agy-1.5")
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
    copies = [str(step / "home" / rel) for rel in FILES]
    env = {"HOME": str(home), "PATH": f"{fake}:/usr/bin:/bin", "FAKE_BWRAP_OUT": str(out),
           "FAKE_COPIES": " ".join(copies), "SECRET_OF_HOST": "x"}
    return {"home": home, "sign_in": sign_in, "token": token, "nested": nested, "contents": contents, "cli": cli,
            "pkg": pkg, "work": work, "step": step, "out": out, "env": env, "copies": copies}


def wrap(h, mode="read", prompt=b"the prompt\n", *args):
    return subprocess.run(["bash", str(WRAP), mode, *(args or (str(h["cli"]), "--model", "m"))], cwd=h["work"],
                          env=h["env"], input=prompt, capture_output=True)


def argv(h) -> list[str]:
    return (h["out"] / "argv").read_bytes().decode().split("\0")[:-1]


def pairs(a: list[str], flag: str) -> list[tuple[str, str]]:
    return [(a[i + 1], a[i + 2]) for i, x in enumerate(a) if x == flag]


def test_the_work_folder_is_a_read_only_bind_and_the_root_is_read_only(host):
    r = wrap(host)
    assert r.returncode == 7, r.stderr  # the exit code of bwrap, that is of the step
    a = argv(host)
    work, step = str(host["work"]), str(host["step"])
    for flag in ("--unshare-all", "--share-net", "--die-with-parent", "--new-session", "--clearenv"):
        assert flag in a[:a.index("--")], flag
    assert (work, work) in pairs(a, "--ro-bind") and (step + "/inputs", step + "/inputs") in pairs(a, "--ro-bind")
    assert {src for src, _ in pairs(a, "--bind")} == {step + "/home", str(host["step"] / "home" / ".gemini"),
                                                     str(host["step"] / "home" / ".agy-projects")}
    end = a.index("--")
    last_ro = max(i for i, x in enumerate(a) if x == "--remount-ro" and a[i + 1] == "/")
    assert last_ro > max(i for i, x in enumerate(a[:end]) if x in ("--bind", "--ro-bind", "--ro-bind-try", "--tmpfs"))
    assert a[a.index("--chdir") + 1] == work


def test_the_environment_is_cleared_then_only_named_variables(host):
    assert wrap(host).returncode == 7
    a = argv(host)
    assert a.index("--clearenv") < min(i for i, x in enumerate(a) if x == "--setenv")
    assert dict(pairs(a, "--setenv")) == {
        "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(host["step"]) + "/home", "TMPDIR": "/tmp",
        "LANG": "C.UTF-8", "WB_NEON_WORK": str(host["work"]), "WB_NEON_INPUTS": str(host["step"]) + "/inputs",
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true", "DISABLE_AUTOUPDATER": "1"}  # 


@pytest.mark.parametrize("prompt", [b"the prompt\n\n\n", "a é prompt with 'quotes' $HOME \\ \t".encode(),
                                    b"-p", b"x" * 120000])
def test_the_stdin_prompt_is_the_p_value_and_the_flag_follows_the_cli(host, prompt):
    assert wrap(host, "read", prompt).returncode == 7
    a = argv(host)
    tail = a[a.index("--") + 1:]
    assert tail == [str(host["cli"]), "-p", prompt.decode(), "--dangerously-skip-permissions", "--model", "m"]


@pytest.mark.parametrize("case", ["other mode", "no mode", "no cli", "long prompt", "nul in prompt", "no sign-in",
                                  "wide mode", "empty sign-in", "link file", "link folder", "link sign-in home",
                                  "no step folder", "home link", "projects link", "projects file"])
def test_a_usage_error_exits_2_and_starts_no_bwrap(host, case, tmp_path):
    mode, prompt, args = "read", b"p", ()
    first = host["sign_in"] / FILES[0]
    if case == "other mode":
        mode = "exec"
    elif case == "no mode":
        mode = str(host["cli"])
    elif case == "no cli":
        args = ("",)
    elif case == "long prompt":
        prompt = b"x" * 120001
    elif case == "nul in prompt":
        prompt = b"a\0b"
    elif case == "no sign-in":
        first.unlink()
    elif case == "wide mode":
        os.chmod(host["sign_in"] / FILES[1], 0o640)
    elif case == "empty sign-in":
        first.write_text("", encoding="utf-8")
    elif case == "link file":
        real = tmp_path / "real-token"
        real.write_text("t\n", encoding="utf-8")
        os.chmod(real, 0o600)
        first.unlink()
        first.symlink_to(real)
    elif case == "link folder":
        folder = first.parent
        moved = tmp_path / "moved"
        folder.rename(moved)
        folder.symlink_to(moved)
    elif case == "link sign-in home":
        moved = tmp_path / "moved-home"
        host["sign_in"].rename(moved)
        host["sign_in"].symlink_to(moved)
    elif case == "no step folder":
        (host["step"] / "inputs").rmdir()
    elif case == "home link":
        victim = tmp_path / "victim"
        victim.mkdir()
        (host["step"] / "home" / ".gemini").symlink_to(victim)
    elif case == "projects link":
        victim = tmp_path / "victim"
        victim.mkdir()
        (host["step"] / "home" / ".agy-projects").symlink_to(victim)
    elif case == "projects file":
        (host["step"] / "home" / ".agy-projects").write_text("x", encoding="utf-8")
    r = wrap(host, mode, prompt, *args)
    assert r.returncode == 2 and r.stderr.startswith(b"wrap-neon: "), (case, r.stderr)
    assert not (host["out"] / "argv").exists()
    assert host["token"].encode() not in r.stderr
    assert not any(os.path.lexists(c) and not os.path.islink(c) for c in host["copies"]) or case == "home link"


def test_the_2_sign_in_files_are_copied_mode_600_and_gone_at_exit(host):
    assert wrap(host).returncode == 7
    assert (host["out"] / "copy-modes").read_text().split() == ["600", "600"]
    for c, text in zip(host["copies"], host["contents"]):
        assert (host["out"] / ("copy-" + os.path.basename(c))).read_text() == text
        assert not os.path.lexists(c)
    assert all((host["sign_in"] / rel).is_file() for rel in FILES)  # the host's files stay


def test_a_file_that_the_cli_writes_beside_a_copy_is_gone_at_exit(host):
    host["env"]["FAKE_STEP"] = "refresh"
    assert wrap(host).returncode == 7
    assert not any(os.path.lexists(os.path.dirname(c)) for c in host["copies"])
    assert (host["step"] / "home" / ".gemini").is_dir()  # the parent folders stay


def test_the_copies_are_gone_after_a_term_to_the_wrapper(host):
    host["env"]["FAKE_STEP"] = "sleep"
    p = subprocess.Popen(["bash", str(WRAP), "read", str(host["cli"])], cwd=host["work"], env=host["env"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for _ in range(100):
        if (host["out"] / "started").exists():
            break
        time.sleep(0.05)
    assert all(os.path.isfile(c) for c in host["copies"])
    p.terminate()  # the fake step exits 0 on TERM: the wrapper still exits 143
    p.communicate(timeout=10)
    assert p.returncode == 128 + 15
    assert not any(os.path.lexists(c) for c in host["copies"])


def test_the_delete_does_not_follow_a_link_that_the_step_made(host, tmp_path):
    """The step makes the folder of the first copy a link to a host folder that holds a file of the same name."""
    victim = tmp_path / "victim"
    victim.mkdir()
    keep = victim / os.path.basename(host["copies"][0])
    keep.write_text("keep\n", encoding="utf-8")
    host["env"].update(FAKE_STEP="link", FAKE_VICTIM=str(victim))
    assert wrap(host).returncode == 7
    assert keep.read_text() == "keep\n"
    assert not os.path.lexists(host["copies"][1])


def test_the_delete_does_not_follow_a_parent_folder_that_the_step_made_a_link(host, tmp_path):
    """The step makes .gemini of its home a link to a host folder that holds the same names."""
    victim = tmp_path / "victim"
    keep = victim / os.path.relpath(host["copies"][0], host["step"] / "home" / ".gemini")
    keep.parent.mkdir(parents=True)
    keep.write_text("keep\n", encoding="utf-8")
    host["env"].update(FAKE_STEP="parent", FAKE_VICTIM=str(victim))
    assert wrap(host).returncode == 7
    assert keep.read_text() == "keep\n"


def test_each_sign_in_value_is_redacted_in_stdout_and_stderr(host):
    host["env"].update(FAKE_STEP="print", FAKE_VALUE=host["nested"])
    r = wrap(host)
    leaked = any(v.encode() in r.stdout + r.stderr for v in (host["token"], host["nested"]))
    assert not leaked, "a sign-in value is in the output"  # first, and with no value: a failure prints no value
    assert r.returncode == 7
    assert r.stdout.splitlines()[0] == b"a <redacted> b"
    assert b"token=<redacted>;" in r.stdout.splitlines() and r.stdout.endswith(b"plain\n")
    assert r.stderr.splitlines()[0] == b"x<redacted>y"
    assert b'"scope": "short"' in r.stdout  # a short value is not a secret


def test_the_instruction_files_are_masked_at_any_depth_and_agents_md_stays(host):
    work, inputs = host["work"], host["step"] / "inputs"
    (work / "GEMINI.md").write_text("x", encoding="utf-8")
    (work / "AGENTS.md").write_text("x", encoding="utf-8")
    for d in (".gemini", ".agents", "sub/.agent", "sub/deep/_agents", "_agent"):
        (work / d).mkdir(parents=True)
    (work / ".gemini" / "GEMINI.md").write_text("x", encoding="utf-8")  # inside a masked folder: no own mask
    (inputs / "GEMINI.md").write_text("x", encoding="utf-8")
    assert wrap(host).returncode == 7
    a = argv(host)
    files = [(src, dst) for src, dst in pairs(a, "--ro-bind") if dst.endswith("GEMINI.md")]
    assert [dst for _, dst in files] == [str(work / "GEMINI.md"), str(inputs / "GEMINI.md")]
    assert all(src.endswith("/empty") and not src.startswith(str(host["work"].parent)) for src, _ in files)
    tmpfs = [a[i + 1] for i, x in enumerate(a) if x == "--tmpfs"]
    assert sorted(tmpfs) == sorted(["/tmp"] + [str(work / d) for d in (".gemini", ".agents", "sub/.agent",
                                                                        "sub/deep/_agents", "_agent")])
    for t in tmpfs[1:]:
        i = [j for j, x in enumerate(a) if x == "--tmpfs" and a[j + 1] == t][0]
        assert a[i + 2:i + 4] == ["--remount-ro", t]
    assert not any(str(work / "AGENTS.md") in x for x in a)
    work_bind = max(i for i, x in enumerate(a) if x == "--ro-bind" and a[i + 1] == str(work))
    assert work_bind < min(i for i, x in enumerate(a) if x == "--tmpfs" and a[i + 1] != "/tmp")


def test_a_masked_name_that_is_a_link_exits_2(host, tmp_path):
    (host["work"] / ".agents").symlink_to(tmp_path)
    r = wrap(host)
    assert r.returncode == 2 and b"a link with a masked name" in r.stderr
    assert not (host["out"] / "argv").exists()


def test_the_hook_files_go_read_only_to_the_config_of_the_step_home(host):
    assert wrap(host).returncode == 7
    a = argv(host)
    conf = str(host["step"] / "home" / ".gemini" / "config")
    assert [dst for src, dst in pairs(a, "--ro-bind") if re.fullmatch(HOOKS, src)] == [conf]
    assert (ROOT / "scripts" / "neon-hooks.json").read_bytes() == (
        ROOT / "tests" / "fixtures" / "antigravity" / "hooks.json").read_bytes()


def test_only_the_named_paths_are_bound(host):
    assert wrap(host).returncode == 7
    a = argv(host)
    work, step = str(host["work"]), str(host["step"])
    etc = {"/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/passwd", "/etc/group", "/etc/localtime",
           "/etc/ssl", "/etc/ca-certificates", "/etc/alternatives"}
    allowed = {"/usr", "/bin", "/sbin", "/lib", "/lib64", str(host["cli"]), str(host["pkg"]), work,
               step + "/home", step + "/inputs", str(host["step"] / "home" / ".gemini"),
               str(host["step"] / "home" / ".agy-projects")} | etc
    binds = pairs(a, "--bind") + pairs(a, "--ro-bind") + pairs(a, "--ro-bind-try")
    assert binds and all(src in allowed or re.fullmatch(HOOKS, src) for src, _ in binds), binds
    home = str(host["home"])
    assert not any(x.startswith((home + "/.ssh", home + "/.config")) for x in a)
    assert all(host["token"] not in x for x in a) and host["token"] not in (host["out"] / "env").read_text()


def test_the_wrap_is_generic_and_portable():
    text = WRAP.read_text(encoding="utf-8")
    assert "\r" not in text and "grep -P" not in text and "declare -A" not in text
    assert "/home/" not in text
    assert os.access(WRAP, os.X_OK)


# The write mode of a Neon build step: the work folder writable, the rest as read.

def test_write_mode_binds_the_work_folder_writable(host):
    r = wrap(host, "write")
    assert r.returncode == 7, r.stderr
    a = argv(host)
    work, step = str(host["work"]), str(host["step"])
    assert (work, work) in pairs(a, "--bind") and (work, work) not in pairs(a, "--ro-bind")
    assert {src for src, _ in pairs(a, "--bind")} == {work, step + "/home", str(host["step"] / "home" / ".gemini"),
                                                     str(host["step"] / "home" / ".agy-projects")}
    assert (step + "/inputs", step + "/inputs") in pairs(a, "--ro-bind")
    last_ro = max(i for i, x in enumerate(a) if x == "--remount-ro" and a[i + 1] == "/")
    assert last_ro > max(i for i, x in enumerate(a[:a.index("--")]) if x in ("--bind", "--ro-bind", "--ro-bind-try",
                                                                           "--tmpfs", "--symlink"))
    assert a[a.index("--") + 1:] == [str(host["cli"]), "-p", "the prompt\n", "--dangerously-skip-permissions",
                                     "--model", "m"]


def test_write_mode_keeps_the_masks_and_the_read_only_hook_files(host):
    work, inputs = host["work"], host["step"] / "inputs"
    (work / "GEMINI.md").write_text("x", encoding="utf-8")
    (work / "sub" / ".gemini").mkdir(parents=True)
    (inputs / "GEMINI.md").write_text("x", encoding="utf-8")
    assert wrap(host, "write").returncode == 7
    a = argv(host)
    files = [dst for src, dst in pairs(a, "--ro-bind") if src.endswith("/empty")]
    assert files == [str(work / "GEMINI.md"), str(inputs / "GEMINI.md")]
    i = a.index(str(work / "sub" / ".gemini"))
    assert a[i - 1] == "--tmpfs" and a[i + 1:i + 3] == ["--remount-ro", str(work / "sub" / ".gemini")]
    work_bind = max(i for i, x in enumerate(a) if x == "--bind" and a[i + 1] == str(work))
    assert work_bind < a.index(str(work / "GEMINI.md")) - 2  # the masks come after the bind they cover
    conf = str(host["step"] / "home" / ".gemini" / "config")
    assert [dst for src, dst in pairs(a, "--ro-bind") if re.fullmatch(HOOKS, src)] == [conf]
    assert [dst for _, dst in pairs(a, "--bind") if dst.startswith(conf)] == [conf + "/projects"]  # 


def test_write_mode_copies_mode_600_and_they_are_gone_at_exit_and_term(host):
    assert wrap(host, "write").returncode == 7
    assert (host["out"] / "copy-modes").read_text().split() == ["600", "600"]
    assert not any(os.path.lexists(c) for c in host["copies"])
    host["env"]["FAKE_STEP"] = "sleep"
    p = subprocess.Popen(["bash", str(WRAP), "write", str(host["cli"]), "--model", "m"], cwd=host["work"],
                         env=host["env"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for _ in range(100):
        if (host["out"] / "started").exists():
            break
        time.sleep(0.05)
    assert all(os.path.isfile(c) for c in host["copies"])
    p.terminate()
    p.communicate(timeout=10)
    assert p.returncode == 128 + 15
    assert not any(os.path.lexists(c) for c in host["copies"])


def test_write_mode_env_adds_the_autoupdate_switches(host):
    assert wrap(host, "write").returncode == 7
    env = dict(pairs(argv(host), "--setenv"))
    for shim_key in ("PATH", "WB_NEON_CLI", "WB_NEON_MODEL"):  # the bin folder and the shim: AC 2
        env.pop(shim_key, None)
    assert env == {"HOME": str(host["step"]) + "/home", "TMPDIR": "/tmp", "LANG": "C.UTF-8",
                   "WB_NEON_WORK": str(host["work"]), "WB_NEON_INPUTS": str(host["step"]) + "/inputs",
                   "AGY_CLI_DISABLE_AUTO_UPDATE": "true", "DISABLE_AUTOUPDATER": "1", "WB_NEON_MODE": "write"}


@pytest.mark.parametrize("mode", ["read", "write"])
def test_both_modes_set_the_autoupdate_switches(host, mode):
    assert wrap(host, mode).returncode == 7
    env = dict(pairs(argv(host), "--setenv"))
    assert (env.get("AGY_CLI_DISABLE_AUTO_UPDATE"), env.get("DISABLE_AUTOUPDATER")) == ("true", "1")


def test_write_mode_also_redacts_the_google_token_forms(host):
    import random
    import string
    chars = string.ascii_letters + string.digits
    def rnd(n):
        return "".join(random.choice(chars) for _ in range(n))
    forms = ["AI" + "za" + rnd(35), "ya" + "29." + rnd(40), "1/" + "/" + rnd(40), "GOC" + "SPX-" + rnd(24)]
    host["env"].update(FAKE_STEP="print", FAKE_VALUE=" ".join(forms))
    r = wrap(host, "write")
    leaked = [f for f in forms + [host["token"], host["nested"]] if f.encode() in r.stdout + r.stderr]
    assert not leaked, f"{len(leaked)} values are in the output"
    assert b"token=<redacted> <redacted> <redacted> <redacted>;" in r.stdout.splitlines()
    assert r.stdout.endswith(b"plain\n") and r.returncode == 7


# The bin folder of write mode: first on PATH, read-only, only the CLI and the shim as claude.

def test_write_mode_puts_a_bin_folder_with_only_the_cli_and_the_shim_first_on_path(host):
    assert wrap(host, "write").returncode == 7
    a = argv(host)
    env = dict(pairs(a, "--setenv"))
    assert env["PATH"] == "/wb-neon-bin:/usr/local/bin:/usr/bin:/bin"
    assert (env["WB_NEON_CLI"], env["WB_NEON_MODEL"]) == (str(host["cli"]), "m")
    into_bin = [(flag, src, dst) for flag in ("--bind", "--ro-bind", "--ro-bind-try", "--symlink")
                for src, dst in pairs(a, flag) if dst.startswith("/wb-neon-bin")]
    [(src, _)] = [(s, d) for f, s, d in into_bin if d == "/wb-neon-bin/claude" and f == "--ro-bind"]
    assert re.fullmatch(SHIM_COPY, src), src  # a copy in the wrap's temporary folder
    assert sorted(into_bin) == [("--ro-bind", src, "/wb-neon-bin/claude"),
                                ("--symlink", str(host["cli"]), "/wb-neon-bin/agy")]
    assert not any(x == "/wb-neon-bin" for x in a)  # no tmpfs or bind of its own: the read-only root holds it
    last_ro = max(i for i, x in enumerate(a) if x == "--remount-ro" and a[i + 1] == "/")
    assert last_ro > max(i for i, x in enumerate(a) if x.startswith("/wb-neon-bin/"))


def test_read_mode_has_no_bin_folder(host):
    assert wrap(host).returncode == 7
    assert not any("wb-neon-bin" in x or "neon-claude-shim" in x for x in argv(host))


@pytest.mark.parametrize("args", [(), ("--model",), ("--output-format", "stream-json")])
def test_write_mode_with_no_model_value_exits_2(host, args):
    r = wrap(host, "write", b"p", str(host["cli"]), *args)
    assert r.returncode == 2 and b"--model" in r.stderr
    assert not (host["out"] / "argv").exists()


def test_write_mode_takes_the_model_in_the_equals_form(host):
    assert wrap(host, "write", b"p", str(host["cli"]), "--model=m2").returncode == 7
    assert dict(pairs(argv(host), "--setenv"))["WB_NEON_MODEL"] == "m2"


# under real bwrap the step moved the bound hook files aside (mv of .gemini/config) and wrote its
# own hook. The wrap copies the 2 files to a folder of its temporary folder, binds .gemini of the step home onto
# itself, then that folder read-only as .gemini/config: a mount point can not be renamed.

@pytest.mark.parametrize("mode", ["read", "write"])
def test_gemini_is_bound_onto_itself_then_the_hook_folder_read_only_as_its_config(host, mode):
    assert wrap(host, mode).returncode == 7
    a = argv(host)
    home = str(host["step"] / "home")
    gem, conf = home + "/.gemini", home + "/.gemini/config"
    def at(flag, src, dst):
        return [i for i in range(len(a) - 2) if a[i:i + 3] == [flag, src, dst]]
    [i_home], [i_gem] = at("--bind", home, home), at("--bind", gem, gem)
    [(src, i_conf)] = [(a[i + 1], i) for i in range(len(a) - 2) if a[i] == "--ro-bind" and a[i + 2] == conf]
    assert re.fullmatch(HOOKS, src), src
    # agy 1.5.17 makes config/projects; exactly 1 writable bind of <step home>/.agy-projects goes there
    [i_proj] = at("--bind", home + "/.agy-projects", conf + "/projects")
    assert i_home < i_gem < i_conf < i_proj < max(i for i, x in enumerate(a) if x == "--remount-ro" and a[i + 1] == "/")
    assert [x for x in a if x.startswith(conf + "/")] == [conf + "/projects"]  # no other path into the folder
    assert [dst for _, dst in pairs(a, "--bind") if dst.startswith(conf)] == [conf + "/projects"]
    assert os.stat(home + "/.agy-projects").st_mode & 0o777 == 0o700
    assert not os.path.exists(src)  # the wrap's temporary folder is gone at exit


def test_a_wider_projects_folder_of_the_step_home_is_made_mode_700(host):
    proj = host["step"] / "home" / ".agy-projects"
    proj.mkdir()
    os.chmod(proj, 0o755)
    assert wrap(host).returncode == 7
    assert os.stat(proj).st_mode & 0o777 == 0o700


REAL_CLI = r"""#!/bin/sh
c="$HOME/.gemini/config"
mkdir "$c/projects/p1" && echo made > "$c/projects/p1/f" && echo "wrote projects"
mv "$c/projects" "$c/projects-old" 2> /dev/null && echo "moved projects"
grep -q " $c/projects " /proc/self/mountinfo && echo "projects is a mount point"
mv "$c" "$HOME/.gemini/old" 2> /dev/null && echo "moved config"
mv "$HOME/.gemini" "$HOME/gemini-old" 2> /dev/null && echo "moved gemini"
( echo x > "$c/x" ) 2> /dev/null && echo "wrote config"
( echo x > "$c/neon-hook.py" ) 2> /dev/null && echo "wrote the hook"
echo "files: $(ls -A "$c" | tr '\n' ' ')"
cd "$c" && printf '%s' '{"toolCall": {"name": "finish", "args": {}}}' | /usr/bin/python3 -I ./neon-hook.py
"""


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="no bwrap")
@pytest.mark.parametrize("mode", ["read", "write"])
def test_under_real_bwrap_the_step_can_not_move_or_write_the_hook_folder_and_the_hook_runs(host, mode):
    (host["pkg"] / "agy-1.5").write_text(REAL_CLI, encoding="utf-8")
    (host["pkg"] / "agy-1.5").chmod(0o755)
    host["env"]["PATH"] = "/usr/bin:/bin"  # the real bwrap
    r = wrap(host, mode)
    out = r.stdout.decode()
    assert r.returncode == 0, (out, r.stderr)
    assert not any(x in out for x in ("moved projects", "moved config", "moved gemini", "wrote config",
                                      "wrote the hook")), out
    assert "wrote projects\n" in out and "projects is a mount point\n" in out, out  # agy 1.5.17 writes it
    assert (host["step"] / "home" / ".agy-projects" / "p1" / "f").read_text() == "made\n"  # the step home's folder
    assert "files: hooks.json neon-hook.py projects \n" in out, out
    assert json.loads(out.splitlines()[-1])["decision"] == "allow", out
    assert (ROOT / "scripts" / "neon-hook.py").read_bytes().startswith(b"#!/usr/bin/python3 -I\n")


def test_the_readme_names_the_projects_mount_and_the_autoupdate_rule_of_both_modes():
    """The checks of AC 4."""
    text = (ROOT / "runner" / "README.md").read_text(encoding="utf-8")
    [para] = [p for p in text.split("\n\n") if "`.agy-projects`" in p]
    assert "`.gemini/config/projects`" in para and "agy 1.5.17" in para
    assert "`projects` is a mount point too, so the step can not rename it" in para
    assert ("Both modes set `AGY_CLI_DISABLE_AUTO_UPDATE=true` and `DISABLE_AUTOUPDATER=1`: a step must not update the"
            " host CLI.") in para
    [write] = [p for p in text.split("\n\n") if p.startswith("**Write mode**")]
    assert "AUTO_UPDATE" not in write and "DISABLE_AUTOUPDATER" not in write  # not a write-mode part any more


# the shim's freeze lock is a flock on its own file. The wrap bound the clone's file
# into each sandbox, so 2 Neon steps of different items took their lock on 1 host inode and the second failed. The
# wrap now binds a copy in its private temporary folder: 1 lock target for each sandbox. This fake bwrap loads the
# shim from the bound copy, takes its lock, and holds it until the other run (FAKE_OTHER) holds its own, or 10 s.
LOCK_BWRAP = r"""#!/usr/bin/env bash
out="$FAKE_BWRAP_OUT"
src=
prev2= prev1=
for a in "$@"; do
    [ "$prev2" = --ro-bind ] && [ "$a" = /wb-neon-bin/claude ] && src=$prev1
    prev2=$prev1 prev1=$a
done
[ -n "$src" ] || exit 9
cp -- "$src" "$out/copy" && stat -c %a "$src" > "$out/copy-mode" && printf '%s' "$src" > "$out/src"
exec /usr/bin/python3 -I - "$src" "$out" "${FAKE_OTHER:-}" <<'PY'
import importlib.machinery, importlib.util, json, os, sys, time
src, out, other = sys.argv[1:]
def load(name):
    loader = importlib.machinery.SourceFileLoader(name, src)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod
first = load("first")
held = []
why = first.lock(held)
open(os.path.join(out, "lock"), "w").write(json.dumps(why))
open(os.path.join(out, "locked"), "w").close()
if other:
    end = time.monotonic() + 30
    while not os.path.exists(os.path.join(other, "locked")):
        if time.monotonic() > end:  # fail the run, do not carry on: the test names the timeout
            open(os.path.join(out, "timeout"), "w").close()
            sys.exit(7)
        time.sleep(0.01)
else:  # a second call of the same sandbox, with the same copy, while the first holds the lock: it must fail closed
    second = load("second")
    proc = os.path.join(out, "proc")
    os.makedirs(os.path.join(proc, "1"))
    open(os.path.join(proc, "1", "comm"), "w").write("bwrap\n")
    open(os.path.join(proc, "4242"), "w").close()  # a pid that a freeze would signal
    signals = []
    second.PROC, second.KILL = proc, lambda pid, sig: signals.append((pid, sig))
    os.environ["HOME"], os.environ["WB_NEON_CLI"] = out, os.path.join(out, "no-cli")
    code = second.main(["-p", "x"])
    open(os.path.join(out, "second"), "w").write(json.dumps({"code": code, "signals": signals}))
PY
"""


def lock_host(h, out):
    fake = out.parent / (out.name + "-bin")
    fake.mkdir()
    (fake / "bwrap").write_text(LOCK_BWRAP, encoding="utf-8")
    os.chmod(fake / "bwrap", 0o755)
    out.mkdir(exist_ok=True)
    return dict(h["env"], PATH=f"{fake}:/usr/bin:/bin", FAKE_BWRAP_OUT=str(out))


def test_the_shim_is_a_copy_in_the_wraps_temporary_folder_and_gone_at_exit(host, tmp_path):
    env = lock_host(host, tmp_path / "o")
    r = subprocess.run(["bash", str(WRAP), "write", str(host["cli"]), "--model", "m"], cwd=host["work"], env=env,
                       input=b"p", capture_output=True)
    assert r.returncode == 0, r.stderr
    src = (tmp_path / "o" / "src").read_text(encoding="utf-8")
    assert re.fullmatch(SHIM_COPY, src) and not os.path.exists(src), src
    assert (tmp_path / "o" / "copy").read_bytes() == (ROOT / "scripts" / "neon-claude-shim.py").read_bytes()
    assert int((tmp_path / "o" / "copy-mode").read_text(), 8) & 0o111  # PATH runs it as claude


def test_2_wrapper_runs_take_the_freeze_lock_at_the_same_time(tmp_path):
    # rework 4: each run has its own host, work folder and step home, so the EXIT clean-up of 1 run can not delete
    # the sign-in copies of the other; a run that waits past its limit fails with the reason below
    hosts = [make_host(tmp_path / "ha"), make_host(tmp_path / "hb")]
    assert hosts[0]["step"] != hosts[1]["step"]
    a, b = tmp_path / "a", tmp_path / "b"
    env_a, env_b = lock_host(hosts[0], a), lock_host(hosts[1], b)
    env_a["FAKE_OTHER"], env_b["FAKE_OTHER"] = str(b), str(a)
    runs = [subprocess.Popen(["bash", str(WRAP), "write", str(h["cli"]), "--model", "m"], cwd=h["work"], env=e,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for h, e in zip(hosts, (env_a, env_b))]
    errs = [p.communicate(timeout=90)[1] for p in runs]
    timed_out = [o.name for o in (a, b) if (o / "timeout").exists()]
    assert not timed_out, f"run {timed_out} waited 30 s for the other run to hold its lock"
    assert [p.returncode for p in runs] == [0, 0], errs
    assert json.loads((a / "lock").read_text()) is None and json.loads((b / "lock").read_text()) is None
    assert (a / "src").read_text() != (b / "src").read_text()  # each run has its own copy


def test_2_calls_of_1_sandbox_still_conflict_and_the_second_fails_closed(host, tmp_path):
    out = tmp_path / "o"
    env = lock_host(host, out)
    r = subprocess.run(["bash", str(WRAP), "write", str(host["cli"]), "--model", "m"], cwd=host["work"], env=env,
                       input=b"p", capture_output=True)
    assert r.returncode == 0, r.stderr
    assert json.loads((out / "lock").read_text()) is None  # the first call holds the lock
    second = json.loads((out / "second").read_text())
    assert second == {"code": 1, "signals": []}  # no freeze, no CLI
    [line] = [json.loads(x) for x in (out / ".wb-nested.jsonl").read_text().splitlines()]
    assert line["exit"] == 1 and "another call is running" in line["status"]
