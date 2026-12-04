#!/usr/bin/python3 -I
"""The PreToolUse hook of a Neon review in scripts/wrap-neon.sh: the gate of the read-only step.

agy runs with --dangerously-skip-permissions (print mode has no other form), so this hook decides each tool call.
The wrap binds it read-only, with neon-hooks.json as hooks.json, into <home>/.gemini/config/.

In print mode agy declares read_file, run_command, write_file, edit_file, search_web, manage_task ... but no grep
or glob tool. So the read-only set is: read_file (and the read tool names of the full list, in case they appear),
finish, and run_command for 1 read-only command with no shell syntax: grep/egrep/fgrep, find (no -exec, -execdir,
-ok, -okdir, -delete, -fprint*, -fls), ls, wc, cat, head, nl. No git, no write, no redirect, no pipe, no ;, &, $,
backtick, parentheses, newline, brace, glob character or tilde (a shell would expand them: ~+ is the working
folder, ~- the last one), and no option that follows a link in a recursion (grep -R, find -L or -follow, ls -L) or
reads file names from a file (--files0-from). Every word and every string argument, resolved with its links (also
the value after the = of an option, each tail of a short option group, and a file: URI), must be inside the work
folder (WB_NEON_WORK) or its inputs folder (WB_NEON_INPUTS): a link in the reviewed repo does not lead out. A
relative word of run_command is taken from its Cwd (itself inside the roots), else from the work folder. A denied
long option is denied in each abbreviation too (--dere). Any other call, and a call it can not read, is denied.

2 modes, from the environment that scripts/wrap-neon.sh and scripts/neon-claude-shim.py set:
- a nested review (WB_NEON_REVIEW=1, set by the claude shim of a build): the read policy above, and run_command
  also for git diff, log, show, status, merge-base, rev-parse and blame with no shell syntax and none of the options
  that write or run a program: --output, --ext-diff, --textconv, -c, -C, --git-dir, --work-tree, --exec-path,
  --submodule, --ignore-submodules and --show-signature (gpg) (a long one in each abbreviation; -c and -C in a short group too), and only
  when each git config entry that the build can write (local, worktree, global, the environment) is a key that runs no program (GIT_SAFE; the shim's
  own environment entries too): else core.fsmonitor, a textconv or filter driver, a pager ... would run. And only
  in a repo with no gitlink (a submodule) in its index or HEAD: git status and git diff go into a submodule and run
  a driver of its own config, which this hook does not read, and a .gitmodules can turn that on whatever the shim
  sets. It wins over write mode, which it inherits.
- write (WB_NEON_MODE=write, a build): an allow list by name, the sandbox of the wrap is the bound:
  read_file, view_file, grep_search, find_by_name, list_dir, run_command, write_file, edit_file and finish. Any other
  name is denied, so a new tool of the CLI is denied too.

stdin: {"toolCall": {"name": ..., "args": {...}}}; stdout: {"decision": "allow" | "deny", "reason": ...}.
Each call is logged (tool name, decision, argument names, path arguments, the command line) to
$HOME/neon-hook.jsonl."""
import json, os, re, shlex, subprocess, sys, time

READ = {"read_file", "view_file", "grep_search", "find_by_name", "list_dir"}
FREE = {"finish"}
CMDS = {"grep", "egrep", "fgrep", "find", "ls", "wc", "cat", "head", "nl"}
FIND_BAD = re.compile(r"^-(exec|execdir|ok|okdir|delete|fprint|fprint0|fprintf|fls)$")
META = re.compile(r"[;&|`$<>()\n\r\\{}*?\[\]~]")
# the options that follow a link inside a recursion; a link named on the command line is resolved by inside().
# A long option is a list of names: getopt takes any unique prefix of a name (--dere), so each prefix is denied.
GREP_FOLLOW = (re.compile(r"^-[^-]*R"), ["dereference-recursive"])
FOLLOW = {"grep": GREP_FOLLOW, "egrep": GREP_FOLLOW, "fgrep": GREP_FOLLOW, "find": (re.compile(r"^-(L|follow)$"), []),
          "ls": (re.compile(r"^-[^-]*L"), ["dereference"])}
# an option that reads the names of the files to read from a file: a file of the repo could name any path. Only wc
# has it as a long option, so only there its prefixes are denied (grep --file is a different option).
FROM_FILE = re.compile(r"^--?files0-from")
FROM_FILE_LONG = {"wc": (FROM_FILE, ["files0-from"])}
WRITE = READ | FREE | {"run_command", "write_file", "edit_file"}
GIT = {"diff", "log", "show", "status", "merge-base", "rev-parse", "blame"}
GIT_BAD = (re.compile(r"^-[^-]*[cC]"), ["output", "ext-diff", "textconv", "git-dir", "work-tree", "exec-path",
                                         "submodule", "ignore-submodules", "show-signature"])
# A repository can make an allowed git command run a program: core.fsmonitor on git status, a textconv, external
# diff or filter driver that .gitattributes names, a pager, an alias, an include of another file ... The build writes
# the repo, so a nested review allows git only when each config entry the build can write (scope local, worktree,
# global: the step home, command: the environment) is a key that runs no program. The system scope is the host's.
GIT_SAFE = re.compile(r"(core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode"
                      r"|symlinks|autocrlf|safecrlf|eol|quotepath|abbrev|checkstat|trustctime)"
                      r"|extensions\.objectformat|user\.(name|email)|init\.defaultbranch|safe\.directory"
                      r"|remote\..+\.(url|pushurl|fetch|push|tagopt|prune|mirror)"
                      r"|branch\..+\.(remote|merge|rebase|pushremote|description))")
# the entries that scripts/neon-claude-shim.py sets in the environment of the nested CLI, as git lists them.
# diff.ignoreSubmodules=all is only a default (a .gitmodules overrides it): gitlink_bad denies git in a repo with a
# submodule, and GIT_BAD the options that turn the recursion on.
GIT_SHIM = {("core.hookspath", "/dev/null"), ("core.fsmonitor", "false"), ("diff.ignoresubmodules", "all")}
REVIEW = os.environ.get("WB_NEON_REVIEW") == "1"
MODE_WRITE = not REVIEW and os.environ.get("WB_NEON_MODE") == "write"
ROOTS = [os.path.realpath(r) for r in (os.environ.get("WB_NEON_WORK"), os.environ.get("WB_NEON_INPUTS")) if r]
OUTSIDE = "read only the files of the work folder and of the inputs folder"


def is_path(v):
    return v.startswith("/") or v.startswith("~") or v.startswith("file:") or ".." in v


def real_path(p, base):
    """The real path of p, a relative p taken from the folder base."""
    p = re.sub(r"^file:(//[^/]*)?", "", p, flags=re.IGNORECASE)  # file:/x, file:///x, file://host/x
    p = os.path.expanduser(p)
    if not os.path.isabs(p):
        p = os.path.join(base, p)
    return os.path.realpath(p)


def inside(p, base=None):
    real = real_path(p, base or ROOTS[0])
    return any(real == r or real.startswith(r.rstrip("/") + "/") for r in ROOTS)


def option_bad(w, short, names):
    """w is a short option that the pattern short matches, or a long option (--x, --x=v) that is a prefix of 1 of
    names."""
    if w.startswith("--"):
        name = w[2:].split("=", 1)[0]
        return bool(name) and any(n.startswith(name) for n in names)
    return bool(short.match(w))


def strings_in(args):
    out = []
    def walk(v):
        if isinstance(v, dict):
            for x in v.values(): walk(x)
        elif isinstance(v, list):
            for x in v: walk(x)
        elif isinstance(v, str):
            out.append(v)
    walk(args)
    return out


def word_paths(w):
    """The paths that 1 word can name: the word, the value after the = of an option, and each tail of a short
    option group (-rf/x names /x)."""
    parts = [w]
    if w.startswith("-"):
        if "=" in w:
            parts.append(w.split("=", 1)[1])
        if not w.startswith("--"):
            parts += [w[i:] for i in range(2, len(w))]
    return parts


def outside(values, base=None):
    """The values that are not inside the roots, a relative value taken from base; [] when each is inside."""
    return [v for v in values if not inside(v, base)]


def git_config_bad(cwd):
    """The reason that the git config seen from the folder cwd makes git run a program, else ''."""
    try:
        p = subprocess.run(["git", "config", "--list", "--show-scope", "-z"], cwd=cwd, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        return f"the git config could not be read ({type(e).__name__})"
    if p.returncode != 0:
        return "the git config could not be read"
    items = p.stdout.decode("utf-8", errors="replace").split("\0")
    for scope, entry in zip(items[0::2], items[1::2]):
        key, _, value = entry.partition("\n")
        if scope == "system" or (scope == "command" and (key, value) in GIT_SHIM) or GIT_SAFE.fullmatch(key):
            continue
        return f"no git in a repo whose config can run a program ({scope} config: {key})"
    return ""


def git_out(args, cwd):
    """The exit code and stdout of 1 git command that runs no driver (it reads the index or a tree only)."""
    p = subprocess.run(["git", *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
    return p.returncode, p.stdout


def gitlink_bad(cwd):
    """The reason to deny git in the repo of the folder cwd when it has a gitlink (a submodule), else ''.

    git status and git diff go into a submodule and run the filter or textconv driver of its own config, which
    git_config_bad does not read; a .gitmodules entry (ignore = none, not even committed) overrides the shim's
    diff.ignoreSubmodules=all. So any mode-160000 entry in the index (git ls-files -s) or in HEAD (git ls-tree -r)
    denies git. Outside a repo there is nothing to check (git itself then fails); an error inside a repo denies."""
    err = "the index or HEAD of the repo could not be read"
    try:
        code, _ = git_out(["rev-parse", "--git-dir"], cwd)
        if code != 0:
            return ""
        code, index = git_out(["ls-files", "-s", "-z", "--", ":/"], cwd)
        if code != 0:
            return err
        code, _ = git_out(["rev-parse", "-q", "--verify", "HEAD"], cwd)  # else no commit yet
        head = b""
        if code == 0:
            code, head = git_out(["ls-tree", "-r", "-z", "--full-tree", "HEAD"], cwd)
            if code != 0:
                return err
    except (OSError, subprocess.SubprocessError) as e:
        return f"{err} ({type(e).__name__})"
    if any(e.startswith(b"160000 ") for e in (index + b"\0" + head).split(b"\0")):
        return "no git in a repo with a submodule (a gitlink): git would run a program of its own config"
    return ""


def command_ok(line, cwd=None):
    if META.search(line):
        return False, "1 read-only command, no shell syntax (no ; & | $ ` < > ( ) \\ { } * ? [ ] ~ or newline)", []
    try:
        words = shlex.split(line)
    except ValueError:
        return False, "the command could not be parsed", []
    if REVIEW and words and words[0] == "git":
        if len(words) < 2 or words[1] not in GIT:
            return False, "a review allows only git " + ", ".join(sorted(GIT)), []
        if any(option_bad(w, *GIT_BAD) for w in words[2:]):
            return False, "no git option that writes or runs a program (--output, --ext-diff, --textconv, -c, -C, " \
                          "--git-dir, --work-tree, --exec-path, --submodule, --ignore-submodules, " \
                          "--show-signature)", []
        bad = git_config_bad(cwd or ROOTS[0]) or gitlink_bad(cwd or ROOTS[0])
        if bad:
            return False, bad, []
    elif not words or words[0] not in CMDS:
        return False, "run_command allows only grep, find, ls, wc, cat, head, nl (read-only; no git)", []
    if words[0] == "find" and any(FIND_BAD.match(w) for w in words[1:]):
        return False, "find with -exec, -ok, -delete or -fprint is not allowed", []
    if any(FROM_FILE.match(w) for w in words[1:]) or \
            words[0] in FROM_FILE_LONG and any(option_bad(w, *FROM_FILE_LONG[words[0]]) for w in words[1:]):
        return False, "no option that reads file names from a file (--files0-from)", []
    if words[0] in FOLLOW and any(option_bad(w, *FOLLOW[words[0]]) for w in words[1:]):
        return False, "no option that follows a link (grep -R, find -L or -follow, ls -L)", []
    out = outside([p for w in words[1:] for p in word_paths(w)], cwd)
    if out:
        return False, OUTSIDE, out
    return True, "", [w for w in words[1:] if is_path(w)]


def decide(call):
    name = str(call.get("name") or "")
    args = call.get("args") or {}
    if not ROOTS:
        return "deny", "the hook has no work folder", []
    if not isinstance(args, dict):
        return "deny", "the hook could not read the call (args)", []
    if MODE_WRITE:
        return ("allow", "", []) if name in WRITE else ("deny", "a build allows only " + ", ".join(sorted(WRITE)), [])
    if name in FREE:
        return "allow", "", []
    if name == "run_command":
        others = outside(strings_in({k: v for k, v in args.items() if k != "CommandLine"}))  # a working folder
        if others:
            return "deny", OUTSIDE, others
        cwd = args.get("Cwd")  # the command runs there: its relative words are taken from there
        if cwd is not None and not isinstance(cwd, str):
            return "deny", "the hook could not read the call (Cwd)", []
        cwd = real_path(cwd, ROOTS[0]) if cwd else None
        ok, why, ps = command_ok(str(args.get("CommandLine") or ""), cwd)
        return ("allow" if ok else "deny"), why, ps
    if name not in READ:
        return "deny", "this review is read-only: read_file, and run_command for grep, find, ls, wc, cat, head, nl", []
    values = strings_in(args)
    out = outside(values)
    if out:
        return "deny", OUTSIDE, out
    return "allow", "", [v for v in values if is_path(v)]


try:
    data = json.load(sys.stdin)
    call = data.get("toolCall") or {}
    d, why, ps = decide(call)
    a = call.get("args") if isinstance(call.get("args"), dict) else {}
    rec = {"t": time.strftime("%H:%M:%S"), "tool": call.get("name"), "decision": d, "arg_names": sorted(a),
           "paths": ps[:10], "command": str(a.get("CommandLine"))[:300] if "CommandLine" in a else None}
except Exception as e:  # an unreadable call is denied
    d, why, rec = "deny", f"the hook could not read the call ({type(e).__name__})", {"error": type(e).__name__}
try:
    with open(os.path.join(os.environ.get("HOME", "/tmp"), "neon-hook.jsonl"), "a") as f:
        f.write(json.dumps(rec) + "\n")
except OSError:
    pass
print(json.dumps({"decision": d, **({"reason": why} if why else {})}))
