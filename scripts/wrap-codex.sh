#!/usr/bin/env bash
# wrap-codex.sh - the write wrap of a Codex build step (the codex adapter with sandbox = "wrap") on a Linux host: run
# the CLI in bubblewrap by the rules of process/sandbox.md, with Codex's own sandbox off. As the wrap of a runner:
#
#   wrap = ["/absolute/path/of/scripts/wrap-codex.sh", "write"]
#
# The step then runs `wrap-codex.sh write <cli> exec [args...]` in the work folder, with the prompt on stdin, which
# goes on to the CLI. The wrapper runs
#   <cli> exec --dangerously-bypass-approvals-and-sandbox -c web_search="disabled" --disable <feature>... [args...]
# with a --disable for each of the FEATURES below (the tools that reach past the work folder), and <cli> the real
# path of the CLI (Codex finds its helpers beside the path it starts from): bwrap is the sandbox,
# and no runner table or adapter argument holds the flags. Inside the wrapper:
#   - the network is shared (the CLI calls the model API); the other namespaces are new;
#   - read-only: /usr (and /bin, /lib, /lib64, /sbin), a list of named /etc files, the package folder of the CLI
#     (2 levels up from the file it links to, with codex-package.json; not the link) and <work folder>.step/inputs;
#   - writable: the work folder, <work folder>.step/home as HOME, and a private /tmp; the rest of the root is
#     read-only and empty: no ~/.ssh, ~/.config, state home or other clone;
#   - the Codex home of the build, $HOME/.config/workbench/codex-build-home (mode 700, no link, with auth.json, the
#     sign-in), is bound writable at <step home>/.codex, so that a token refresh is kept; config.toml, .env (Codex
#     loads it into its environment), skills/, plugins/, AGENTS.md and AGENTS.override.md in it are bound read-only
#     on top (the wrap makes each one empty,
#     mode 600 or 700, when it is missing). The step can read the sign-in;
#   - AGENTS.override.md, GEMINI.md, .codex, .gemini, .agents, .agent, _agents and _agent at any depth of the work
#     folder and the inputs are masked (an empty read-only folder or file); AGENTS.md stays and steers the CLI;
#   - /wb-codex-bin, read-only, first on PATH, holds only the CLI (its real path) as codex and codex-claude-shim.py
#     as claude, so that a self-review runs Codex read-only and no other host CLI; WB_CODEX_CLI (the real path too)
#     and WB_CODEX_MODEL (the -m value of the arguments, required) tell the shim what to run;
#   - the environment is cleared, then only PATH, HOME, TMPDIR, LANG, WB_CODEX_CLI and WB_CODEX_MODEL are set.
#
# The wrapper stays while the step runs, and replaces in the step's stdout and stderr each value of auth.json (read
# on the host before bwrap starts, since the step can write it: the whole trimmed content, each line and each JSON string value of 20 or more
# characters) and each token form (the jwt, openai-key and google-* classes of scripts/patterns.txt, and rt_...)
# with <redacted>. A token that Codex refreshes during the step is caught by its form only.
#
# Exit: the exit code of the step; 2 for a usage error (then bwrap does not start): a mode other than write, a
# command whose first argument after the CLI is not exec, a -s or --sandbox argument (the wrap is the sandbox), no
# -m value, a CLI with no package folder, a missing, linked or wider Codex home or auth.json, a link at a read-only
# name of the Codex home or at <step home>/.codex, or a masked name that is a link or not a file or a folder.
# Linux only (bwrap, stat -c); python3 for the filter of the output. bash 3.2: no associative arrays.

set -u
die() { echo "wrap-codex: $1" >&2; exit 2; }
usage="usage: wrap-codex.sh write <cli> exec [args...] (the prompt on stdin)"
CODEX_HOST="$HOME/.config/workbench/codex-build-home"
RO_FILES=(config.toml .env AGENTS.md AGENTS.override.md)
RO_DIRS=(skills plugins)
# the same list as FEATURES of scripts/codex-claude-shim.py
FEATURES=(apps plugins remote_plugin browser_use browser_use_external browser_use_full_cdp_access
          browser_annotation_api computer_use in_app_browser image_generation view_image multi_agent tool_suggest
          skill_mcp_dependency_install skill_search hooks goals realtime_conversation daemon_auto_start in_app_chat
          in_app_dictation in_app_local_automation in_app_updates in_app_voice plugin_sharing workspace_dependencies)

[ "${1:-}" = write ] || die "$usage"
shift
[ $# -ge 1 ] || die "$usage"
command -v python3 > /dev/null || die "no python3 for the filter of the step output"
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P) || die "cannot find the folder of the wrap"
for f in codex-claude-shim.py patterns.txt; do
    [ -f "$here/$f" ] || die "no wrap file: $here/$f"
done

work=$(pwd -P) || die "cannot read the work folder"
step="$work.step"
[ -d "$step/home" ] && [ -d "$step/inputs" ] || die "no step folder (home and inputs): $step"
step_home="$step/home"
[ ! -L "$step_home/.codex" ] || die "a link where the Codex home goes: $step_home/.codex"

# The Codex home: a folder, no link, mode 700 (or narrower); auth.json in it a file, no link, mode 600, not empty.
[ -d "$CODEX_HOST" ] && [ ! -L "$CODEX_HOST" ] || die "no Codex home: $CODEX_HOST"
mode=$(stat -c %a -- "$CODEX_HOST") || die "cannot read the mode of $CODEX_HOST"
case "$mode" in [1-7]00) ;; *) die "the Codex home must have mode 0700: $CODEX_HOST" ;; esac
auth="$CODEX_HOST/auth.json"
[ ! -L "$auth" ] && [ -f "$auth" ] || die "no sign-in file: $auth"
mode=$(stat -c %a -- "$auth") || die "cannot read the mode of $auth"
case "$mode" in [4-6]00) ;; *) die "the sign-in file must have mode 0600: $auth" ;; esac
[ -s "$auth" ] && [ -r "$auth" ] || die "the sign-in file is empty or unreadable: $auth"
# The values to redact, read now: the step can rewrite auth.json (a refresh, or on purpose) once it runs.
auth_data=$(cat -- "$auth") && [ -n "$auth_data" ] || die "cannot read the sign-in file: $auth"
# The read-only names: empty when missing, never a link (a link would bind a host path read-only into the step).
for n in "${RO_FILES[@]}" "${RO_DIRS[@]}"; do
    [ ! -L "$CODEX_HOST/$n" ] || die "a link in the Codex home: $CODEX_HOST/$n"
done
for n in "${RO_FILES[@]}"; do
    [ -e "$CODEX_HOST/$n" ] || (umask 077 && : > "$CODEX_HOST/$n") || die "cannot make $CODEX_HOST/$n"
    [ -f "$CODEX_HOST/$n" ] || die "not a file: $CODEX_HOST/$n"
done
for n in "${RO_DIRS[@]}"; do
    [ -e "$CODEX_HOST/$n" ] || (umask 077 && mkdir -- "$CODEX_HOST/$n") || die "cannot make $CODEX_HOST/$n"
    [ -d "$CODEX_HOST/$n" ] || die "not a folder: $CODEX_HOST/$n"
done

cli=$1
shift
[ "${1:-}" = exec ] || die "the first argument after the CLI must be exec: $usage"
shift
real=$(readlink -f -- "$cli") || die "cannot resolve the CLI: $cli"
[ -f "$real" ] || die "the CLI is not a file: $cli"
pkg=$(dirname -- "$(dirname -- "$real")")
[ -f "$pkg/codex-package.json" ] || die "no codex-package.json in the package folder of the CLI: $pkg"
model= prev=
for a in "$@"; do
    [ "$prev" != -m ] && [ "$prev" != --model ] || model=$a
    case "$a" in
        --model=*) model=${a#--model=} ;;
        -s*|--sandbox|--sandbox=*) die "the wrap is the sandbox: no -s or --sandbox argument: $a" ;;
    esac
    prev=$a
done
[ -n "$model" ] || die "the wrap needs the -m value of the CLI for the claude shim"

pid= term= tmp=
trap '[ -z "$tmp" ] || rm -rf -- "$tmp"' EXIT
trap 'term=1; [ -z "$pid" ] || kill -TERM "$pid" 2>/dev/null' TERM
# tmp: the list of the masked names, the empty file of a mask, and the 2 fifos of the output.
tmp=$(mktemp -d) && : > "$tmp/empty" || die "cannot make a temporary folder"

args=(--unshare-all --share-net --die-with-parent --new-session --clearenv)
for d in /bin /sbin /lib /lib64; do
    if [ -L "$d" ]; then
        args+=(--symlink "$(readlink -- "$d")" "$d")
    elif [ -d "$d" ]; then
        args+=(--ro-bind "$d" "$d")
    fi
done
args+=(--ro-bind /usr /usr --proc /proc --dev /dev --tmpfs /tmp)
for f in /etc/resolv.conf /etc/hosts /etc/nsswitch.conf /etc/passwd /etc/group /etc/localtime \
         /etc/ssl /etc/ca-certificates /etc/alternatives; do
    args+=(--ro-bind-try "$f" "$f")
done
args+=(--bind "$work" "$work" --bind "$step_home" "$step_home" --ro-bind "$step/inputs" "$step/inputs"
       --bind "$CODEX_HOST" "$step_home/.codex")
# The read-only parts of the Codex home, after the writable bind they cover.
for n in "${RO_FILES[@]}" "${RO_DIRS[@]}"; do
    args+=(--ro-bind "$CODEX_HOST/$n" "$step_home/.codex/$n")
done
# The package folder of the CLI, after every writable bind: one that holds it does not cover it.
args+=(--ro-bind "$pkg" "$pkg")
# The masks, after the binds they cover. find does not follow a link; a link with a masked name can point
# anywhere in the sandbox, so it is refused.
find "$work" "$step/inputs" \( -name AGENTS.override.md -o -name GEMINI.md -o -name .codex -o -name .gemini \
     -o -name .agents -o -name .agent -o -name _agents -o -name _agent \) -print0 -prune > "$tmp/masks" ||
    die "cannot search the work folder for the masked names"
while IFS= read -r -d '' p; do
    if [ -L "$p" ]; then
        die "a link with a masked name: $p"
    elif [ -d "$p" ]; then
        args+=(--tmpfs "$p" --remount-ro "$p")
    elif [ -f "$p" ]; then
        args+=(--ro-bind "$tmp/empty" "$p")  # not /dev/null: a device node of a user namespace can not be opened
    else
        die "a masked name that is not a file or a folder: $p"
    fi
done < "$tmp/masks"
# bwrap makes /wb-codex-bin in its root, which --remount-ro / makes read-only.
args+=(--symlink "$real" /wb-codex-bin/codex --ro-bind "$here/codex-claude-shim.py" /wb-codex-bin/claude
       --remount-ro /
       --chdir "$work"
       --setenv PATH /wb-codex-bin:/usr/local/bin:/usr/bin:/bin --setenv HOME "$step_home" --setenv TMPDIR /tmp
       --setenv LANG C.UTF-8 --setenv WB_CODEX_CLI "$real" --setenv WB_CODEX_MODEL "$model")
mkfifo -- "$tmp/out" "$tmp/err" || die "cannot make the fifos of the output"

# redact: copy stdin to stdout byte for byte, NUL bytes too, with each value of auth.json and each token form
# replaced. A literal match by line (no value has a newline). auth.json comes on fd 3, as it was before the step
# started (a here-string: bash unlinks its temporary file at once). -I: no module from the work folder.
redact() {
    python3 -I -c '
import json, re, sys
forms = [re.compile(x.split(None, 1)[1].strip().encode()) for x in open(sys.argv[1]).read().splitlines()
         if x.startswith(("jwt ", "openai-key ", "google-")) and len(x.split(None, 1)) == 2]
forms.append(re.compile(rb"(^|[^A-Za-z0-9_-])rt_[A-Za-z0-9_.-]{20,}"))  # the refresh token: not in patterns.txt
values = set()
data = open(3, "rb").read()
values.add(data.strip())
values.update(x.strip() for x in data.splitlines() if len(x.strip()) >= 20)
try:
    stack = [json.loads(data)]
except ValueError:
    stack = []
while stack:
    v = stack.pop()
    if isinstance(v, dict):
        stack += v.values()
    elif isinstance(v, list):
        stack += v
    elif isinstance(v, str) and len(v) >= 20:
        values.add(v.encode("utf-8"))
values = sorted((v for v in values if v), key=len, reverse=True)  # a value inside a longer one goes after it
for line in sys.stdin.buffer:
    for v in values:
        line = line.replace(v, b"<redacted>")
    for f in forms:  # a form that starts (^|[^...]) has a boundary group: it stays, it is no part of the credential
        line = f.sub((lambda m: m.group(1) + b"<redacted>") if f.pattern.startswith(b"(^|[^") else b"<redacted>", line)
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()
' "$here/patterns.txt" 3<<< "$auth_data"
}

[ -z "$term" ] || exit 143
flags=(--dangerously-bypass-approvals-and-sandbox -c 'web_search="disabled"')
for f in "${FEATURES[@]}"; do
    flags+=(--disable "$f")
done
# <&0: a background job of a script gets /dev/null as stdin otherwise, and the prompt is on stdin.
bwrap "${args[@]}" -- "$real" exec "${flags[@]}" "$@" <&0 > "$tmp/out" 2> "$tmp/err" &
pid=$!
redact < "$tmp/out" &
out_pid=$!
redact < "$tmp/err" >&2 &
err_pid=$!
[ -n "$term" ] || wait "$pid"
code=$?
if [ -n "$term" ]; then
    kill -TERM "$pid" 2>/dev/null
    wait "$pid"
    code=143
fi
# A TERM between the fork of the step and its open of a fifo would leave a filter in its open: a writer ends it.
: 5<>"$tmp/out" 6<>"$tmp/err"
wait "$out_pid" "$err_pid"
exit "$code"
