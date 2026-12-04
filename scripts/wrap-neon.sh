#!/usr/bin/env bash
# wrap-neon.sh - the wrap of a Neon step (the antigravity adapter, agy) on a Linux host: run the CLI in
# bubblewrap by the rules of process/sandbox.md, read-only for a review, with a writable work folder for a build.
# As the wrap of a runner:
#
#   wrap = ["/absolute/path/of/scripts/wrap-neon.sh", "read"]     (a review)
#   wrap = ["/absolute/path/of/scripts/wrap-neon.sh", "write"]    (a build)
#
# The step then runs `wrap-neon.sh <mode> <cli> [args...]` in the work folder, with the prompt on stdin. agy has no
# stdin form and no permission mode for print mode, so the wrapper runs
#   <cli> -p <prompt> --dangerously-skip-permissions [args...]
# and the hook (neon-hook.py, with neon-hooks.json as hooks.json) is the gate: it allows only the read tools inside
# the work folder and the inputs. The wrap copies the 2 files to a folder of its own temporary folder, binds
# <step home>/.gemini onto itself and that folder read-only as <step home>/.gemini/config: a mount point can not be
# renamed (EBUSY), so the step can not move the hook aside, and the sandbox can not reach the host's folder.
# agy 1.5.17 makes .gemini/config/projects at start, so the hook folder holds an empty mount point projects, and the
# wrap binds <step home>/.agy-projects (mode 700) writable on it: config stays read-only, and projects can not be
# renamed either.
# Write mode is read mode but for the 3 parts below marked "write". Inside the wrapper:
#   - the network is shared (the CLI calls the model API); the other namespaces are new;
#   - read-only: /usr (and /bin, /lib, /lib64, /sbin), a list of named /etc files, the CLI and the folder of the
#     file it links to, the work folder (the current folder) and <work folder>.step/inputs;
#   - write: the work folder is writable;
#   - GEMINI.md, .gemini, .agents, .agent, _agents and _agent at any depth of the work folder and the inputs are
#     masked (an empty read-only folder or file), so that no file of the reviewed repo instructs the CLI;
#     AGENTS.md stays;
#   - <work folder>.step/home is HOME, writable; /tmp is private; the rest of the root is read-only and empty;
#   - the environment is cleared, then only PATH, HOME, TMPDIR, LANG, WB_NEON_WORK, WB_NEON_INPUTS,
#     AGY_CLI_DISABLE_AUTO_UPDATE=true and DISABLE_AUTOUPDATER=1 (a step never updates the host CLI) are set;
#     write: also WB_NEON_MODE=write (the hook's mode);
#   - write: /wb-neon-bin, read-only, first on PATH, holds only the CLI (agy) and a copy of neon-claude-shim.py as
#     claude, so that a self-review runs Neon and no other host CLI; WB_NEON_CLI and WB_NEON_MODEL (the --model
#     value of the arguments, required in write mode) tell the shim what to run.
#
# The sign-in: the 2 sign-in files of the CLI, in $HOME/.config/workbench/antigravity-home (each mode 600, no link
# in the file or its folders), are copied mode 600 to the same names in the step home. The wrapper deletes the
# folder of each copy, with what the CLI wrote there (a refreshed token), when the step ends (exit or TERM), never
# through a link. KILL cannot be trapped: after a KILL (a
# timeout of the runner) the copies stay in the step home until the next step gets a new home.
#
# The wrapper stays while the step runs, and replaces each value of the sign-in files (the whole trimmed content,
# each line of 20 or more characters, and each JSON string value of 20 or more characters) in the step's stdout and
# stderr with <redacted>; write: also each Google form (the google-* classes) of scripts/patterns.txt (a shell prints more
# than the 2 files).
#
# Exit: the exit code of the step; 2 for a usage error (then bwrap does not start): a mode other than read or write, a prompt
# over 120,000 bytes (Linux takes at most 128 KiB in 1 argument) or with a NUL byte, a missing, empty, wider or
# linked sign-in file, a link where a copy goes, a link or a non-folder at <step home>/.agy-projects, or a masked
# name that is a link or not a file or a folder. Linux only (bwrap, stat -c); python3 for the filter of the output.
# bash 3.2: no associative arrays.

set -u
die() { echo "wrap-neon: $1" >&2; exit 2; }
usage="usage: wrap-neon.sh read|write <cli> [args...] (the prompt on stdin)"
MAX_PROMPT=120000
SIGN_IN="$HOME/.config/workbench/antigravity-home"
FILES=(.gemini/antigravity-cli/antigravity-oauth-token .config/antigravity/credential-user-scope)

wmode=${1:-}
[ "$wmode" = read ] || [ "$wmode" = write ] || die "$usage"
shift
[ $# -ge 1 ] || die "$usage"
command -v python3 > /dev/null || die "no python3 for the filter of the step output"
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P) || die "cannot find the folder of the wrap"
for f in neon-hook.py neon-hooks.json patterns.txt neon-claude-shim.py; do
    [ -f "$here/$f" ] || die "no hook file: $here/$f"
done

work=$(pwd -P) || die "cannot read the work folder"
step="$work.step"
[ -d "$step/home" ] && [ -d "$step/inputs" ] || die "no step folder (home and inputs): $step"
step_home="$step/home"

# The prompt, byte for byte: read stops at a NUL byte with status 0, at the end of the input with status 1.
if IFS= read -r -d '' prompt; then
    die "the prompt holds a NUL byte"
fi
size=$(($(printf '%s' "$prompt" | wc -c)))
[ "$size" -le "$MAX_PROMPT" ] || die "the prompt has $size bytes, over $MAX_PROMPT"

# The sign-in files: no link in the folder, its subfolders or the file; mode 600 (or narrower); not empty.
[ -d "$SIGN_IN" ] && [ ! -L "$SIGN_IN" ] || die "no sign-in folder: $SIGN_IN"
for rel in "${FILES[@]}"; do
    p=$SIGN_IN
    for part in ${rel//\// }; do
        p="$p/$part"
        [ ! -L "$p" ] || die "a link in the sign-in path: $p"
    done
    [ -f "$p" ] || die "no sign-in file: $p"
    mode=$(stat -c %a -- "$p") || die "cannot read the mode of $p"
    case "$mode" in [4-6]00) ;; *) die "the sign-in file must have mode 0600: $p" ;; esac
    [ -s "$p" ] && [ -r "$p" ] || die "the sign-in file is empty or unreadable: $p"
done

cli=$1
shift
real=$(readlink -f -- "$cli") || die "cannot resolve the CLI: $cli"
[ -f "$real" ] || die "the CLI is not a file: $cli"
model= prev=
for a in "$@"; do
    [ "$prev" != --model ] || model=$a
    case "$a" in --model=*) model=${a#--model=} ;; esac
    prev=$a
done
[ "$wmode" = read ] || [ -n "$model" ] || die "write mode needs the --model value of the CLI for the claude shim"

pid= term= tmp= copied=
# No rm through a folder that the step made a symlink: it could point at a host folder. rm -r does not follow a link.
cleanup() {
    [ -n "$copied" ] || return 0
    for rel in "${FILES[@]}"; do
        dir=$(dirname -- "$step_home/$rel")
        [ "$(readlink -f -- "$dir")" != "$dir" ] || rm -rf -- "$dir"
    done
}
trap 'cleanup; [ -z "$tmp" ] || rm -rf -- "$tmp"' EXIT
trap 'term=1; [ -z "$pid" ] || kill -TERM "$pid" 2>/dev/null' TERM
# tmp: the list of the masked names, the empty file of a mask, the hook folder (with the mount point projects), the
# copy of the claude shim (write mode), and the 2 fifos of the output.
tmp=$(mktemp -d) && : > "$tmp/empty" && mkdir "$tmp/hooks" "$tmp/hooks/projects" &&
    cp -- "$here/neon-hooks.json" "$tmp/hooks/hooks.json" && cp -- "$here/neon-hook.py" "$tmp/hooks/neon-hook.py" ||
    die "cannot make a temporary folder"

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
work_bind=--ro-bind
[ "$wmode" = read ] || work_bind=--bind
args+=(--ro-bind "$cli" "$cli" --ro-bind "$(dirname -- "$real")" "$(dirname -- "$real")"
       "$work_bind" "$work" "$work" --bind "$step_home" "$step_home" --ro-bind "$step/inputs" "$step/inputs")
# The masks, after the binds they cover. find does not follow a link; a link with a masked name can point
# anywhere in the sandbox, so it is refused.
find "$work" "$step/inputs" \( -name GEMINI.md -o -name .gemini -o -name .agents -o -name .agent -o -name _agents \
     -o -name _agent \) -print0 -prune > "$tmp/masks" || die "cannot search the work folder for the masked names"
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
path=/usr/local/bin:/usr/bin:/bin
if [ "$wmode" = write ]; then
    # bwrap makes /wb-neon-bin in its root, which --remount-ro / makes read-only. The shim is a copy in $tmp, not the
    # file of the clone: its freeze takes a flock on its own file, so each sandbox needs its own inode (2 steps at the
    # same time would else lock each other out). The EXIT trap deletes it with $tmp.
    cp -- "$here/neon-claude-shim.py" "$tmp/claude" && chmod 555 -- "$tmp/claude" || die "cannot copy the claude shim"
    args+=(--symlink "$cli" /wb-neon-bin/agy --ro-bind "$tmp/claude" /wb-neon-bin/claude)
    path="/wb-neon-bin:$path"
fi
args+=(--bind "$step_home/.gemini" "$step_home/.gemini" --ro-bind "$tmp/hooks" "$step_home/.gemini/config"
       --bind "$step_home/.agy-projects" "$step_home/.gemini/config/projects"
       --remount-ro /
       --chdir "$work"
       --setenv PATH "$path" --setenv HOME "$step_home" --setenv TMPDIR /tmp
       --setenv LANG C.UTF-8 --setenv WB_NEON_WORK "$work" --setenv WB_NEON_INPUTS "$step/inputs"
       --setenv AGY_CLI_DISABLE_AUTO_UPDATE true --setenv DISABLE_AUTOUPDATER 1)  # a step never updates the host CLI
if [ "$wmode" = write ]; then
    args+=(--setenv WB_NEON_CLI "$cli" --setenv WB_NEON_MODEL "$model" --setenv WB_NEON_MODE write)
fi

# The projects folder of agy (1.5.17 makes .gemini/config/projects): no link, mode 700.
proj="$step_home/.agy-projects"
[ ! -L "$proj" ] && (umask 077 && mkdir -p -- "$proj" 2> /dev/null) && chmod 700 -- "$proj" ||
    die "no folder (or a link) at $proj"

# The copies: no link where they go (the step home is new for each step, so a link there is an error).
copied=1
for rel in "${FILES[@]}"; do
    dir=$(dirname -- "$step_home/$rel")
    # umask 077: the folders and the file are never wider than 700 and 600.
    (umask 077 && mkdir -p -- "$dir") || die "cannot make $dir"
    [ "$(readlink -f -- "$dir")" = "$dir" ] && [ ! -L "$step_home/$rel" ] || die "a link where a sign-in copy goes: $dir"
    (umask 077 && cp -- "$SIGN_IN/$rel" "$step_home/$rel" && chmod 600 -- "$step_home/$rel") ||
        die "cannot copy the sign-in file to $step_home/$rel"
done
mkfifo -- "$tmp/out" "$tmp/err" || die "cannot make the fifos of the output"

# redact: copy stdin to stdout byte for byte, NUL bytes too, with each value of the sign-in files replaced. A
# literal match by line (no value has a newline). It reads the host's files, which the step cannot change.
# -I: no module from the work folder. The first argument: scripts/patterns.txt, of which only the google-* classes
# are read, or "" (read mode).
redact() {
    python3 -I -c '
import json, re, sys
forms = [re.compile(x.split(None, 1)[1].strip().encode()) for x in open(sys.argv[1]).read().splitlines()
         if x.startswith("google-") and len(x.split(None, 1)) == 2] if sys.argv[1] else []
values = set()
for path in sys.argv[2:]:
    raw = open(path, "rb").read()
    values.add(raw.strip())
    values.update(x.strip() for x in raw.splitlines() if len(x.strip()) >= 20)
    try:
        stack = [json.loads(raw)]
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
' "$forms" "${FILES[@]/#/$SIGN_IN/}"
}
forms=
[ "$wmode" = read ] || forms="$here/patterns.txt"

[ -z "$term" ] || exit 143
bwrap "${args[@]}" -- "$cli" -p "$prompt" --dangerously-skip-permissions "$@" > "$tmp/out" 2> "$tmp/err" &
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
