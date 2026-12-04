# runner: run 1 step on any configured runner

The runner core knows 1 operation, "run a step" ([process/runner-contract.md](../process/runner-contract.md)): a prompt file, in a work folder, on a runner named in config, with a time limit. It gives the same result form for each runner, so that the stage machine and any front end need no code that knows the vendor.

```sh
python -m runner.step --folder F --prompt P --timeout S --runner R [--out D]
```

```python
from runner.step import run_step
counters = run_step(folder, prompt_file, timeout_s, runner, out_dir)
```

## The result

The last line of the command is

```
STEP: <status> <runner>: <the last line of the step, or the reason>
```

| Status | When |
|---|---|
| `OK` | The last non-empty line of the reply matches 1 allowed last line of the prompt. A non-zero exit code is still `OK`; the code is in the counters. Not for the `claude` adapter: its stream can end with an allowed line of an earlier turn, then a crash, so a non-zero exit is `FAILED` |
| `INVALID` | The CLI exited 0, but the reply has no final text, or its last line is not an allowed line |
| `TIMEOUT` | The time limit passed. The step stopped the CLI and every child process (the process tree and its job on Windows, the process group on POSIX). The usage that the CLI printed before the limit still counts. If the tree kill fails, the step still kills the CLI itself, the status stays `TIMEOUT`, and the reason says that the tree kill failed |
| `UNAVAILABLE` | The CLI is not on PATH, or it is there but does not start. Or a `claude` runner with no `wrap` has no credential to redact (below), so the CLI does not start. Or the runner has `require_commands = true` and the run is not a result: no command item ran, no command ended with exit code 0, or an error item is not a stream retry, whatever the last line says (the reason starts with `no command ran`). Or an `antigravity` runner has `require_reads = true` and no `read_file` call finished (`no read_file ran`) |
| `FAILED` | A non-zero exit with no allowed last line; for the `claude` and `antigravity` adapters, each non-zero exit. For the `antigravity` adapter, also a run whose result status is not `SUCCESS` (the reason names the status) or that has no result event, whatever the last line says, and a quota stop (below; the reason starts with `quota stop: `), whatever the last line says, also at the time limit. Or the output capture failed (below), whatever the last line says, also at the time limit |

The exit code is 0 for each status. A usage error (a bad argument, an unknown runner or adapter, a bad runner table, a prompt with no last-line block, a missing work folder) prints a message on stderr and exits 2, with no STEP line and no run folder.

**The allowed last lines** are the lines of the first fenced block after "The last line of your reply is exactly" in the prompt file. In each line, `<...>` stands for 1 or more characters; all other text is literal. The match is on the whole line. When the last non-empty line of the reply is a closing fence (`` ``` `` alone, trailing white space allowed) and an earlier line opens that fence (`` ``` `` with any info string; fences pair from the top), the last non-empty line inside that block is the last line. Text after the closing fence, an empty block, a closing fence with no opener and a line in inline backticks do not match. CRLF replies work the same.

**The run folder** is `--out`, else a new folder under `runs/` of this repo, which git ignores. It holds:

- `counters.json`: runner, adapter, model, the guard of the runner (`guard`, below), the prompt path and the SHA-256 of its bytes, start and end time (UTC), seconds, the CLI's own seconds where it gives them, input, output, cache-read and cache-write tokens, dollars (`usd`), status, last line, reason and the exit code of the CLI. A counter that the runner does not give is `null`. The token counts are the raw values of the CLI: Claude gives input without the cache reads, Codex gives input with the cached tokens and the cache writes included (`cached_input_tokens` and `cache_write_input_tokens`; the dollars price only the rest as input, and a cache write at the 5-minute multiplier of `prices.json`). A codex that does not print `cache_write_input_tokens` gives a cache-write count of `null`. A runner with a `wrap` adds `wrap`, the wrap command. The codex adapter adds `commands`, the count of the command items of the run (`command_execution`, 1 for each item id).
- `stdout.txt` and `stderr.txt`: the raw output of the CLI. For the `claude` adapter, `stdout.txt` is the stream of the whole run, 1 JSON object on each line, tool results included. So that no token is stored there, the step replaces the value of each credential variable of the CLI's environment (`CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`) with `<redacted>` as the CLI writes, before a byte reaches either file: the output then goes through 2 pipes, so no token is on the disk during the run or after the runner dies. A CLI can also sign in through its credentials file, with no variable: so for a runner with no `wrap`, the step reads `.credentials.json` in `CLAUDE_CONFIG_DIR` of the CLI's environment (a relative one in the work folder, where the CLI starts), else in `.claude` of the home folder, before the start, and each JSON string value of 20 or more characters, at any depth, is a secret too. Such a value must be printable ASCII with no `"` and no `\`, since the CLI could print another form of it; else the file counts as one that can not be parsed. With no secret at all the CLI does not start: the step is `UNAVAILABLE`, `no credential to redact`, or `the credentials file of the CLI can not be read` for a file that exists but can not be read or parsed; the reason holds no path and no text of the file. A wrapped runner reads no file: the wrap has its own home, and the wrap of a Linux host also redacts the token that it holds as the step writes. A child that keeps a pipe open after the CLI ends gets 5 seconds, then its output is dropped. When a write or the close of either file fails (a full disk, for example), the output is lost: the step stops the CLI and every child at once, drops the rest, and is `FAILED`, with a reason that starts with `the output capture failed:` and the error.
- `nested.jsonl`: for an `antigravity` or `codex` runner with a `wrap`, a copy of the nested log that the `claude` shim of the build wrap left in the step home ([antigravity](#antigravity), [codex build](#codex-build)).
- `reply.txt`: the text of each turn of the reply, in order, joined with 1 empty line, in UTF-8; only when the adapter gives it and the run has a result text (the `claude` adapter: 1 turn for each `result` object, a late notification opens 1 more; the `codex` adapter: the text of the last completed message item, the same text as `final_text`, with no file when there is no message). Another adapter writes none, so the reader of a reply takes `reply.txt` when it exists, else `stdout.txt`. The status, the last line and the counters come from the last result only.

The step writes nothing in the work folder; the CLI may.

**Dollars** come from `cost/prices.json` through the price code of `cost/cost.py`, at list price. A model that `prices.json` does not list gives `"unpriced"`, never 0. No price is in the runner code. The opencode adapter reports each run as 1 call of the model `local`, which `prices.json` lists at $0, so its `usd` is 0.0; only a runner with the adapter `opencode` may name the model `local`.

## Runners

A runner is a `[runners.<name>]` table of `config/workbench.toml` (the local file, which git ignores), else of `config/workbench.example.toml`. The role map in `config/personas.toml` (else the example) names the runner of each role.

```toml
[runners.claude]
adapter = "claude"
model = "claude-opus-5-5"
allowed_tools = ["Read", "Grep", "Glob", "Edit", "Write"]
setting_sources = []

[runners.codex]
adapter = "codex"
model = "gpt-6.1-sol"
sandbox = "read-only"

[runners.neon]
adapter = "antigravity"
model = "gemini-4-neon-high"
require_reads = true
wrap = ["/absolute/path/of/scripts/wrap-neon.sh", "read"]

[runners.neon-build]
adapter = "antigravity"
model = "gemini-4-neon-high"
wrap = ["/absolute/path/of/scripts/wrap-neon.sh", "write"]

[runners.codex-build]
adapter = "codex"
model = "gpt-6.1-sol"
sandbox = "wrap"
wrap = ["/absolute/path/of/scripts/wrap-codex.sh", "write"]
require_commands = true
```

Each adapter accepts only its own keys. An unknown key is a usage error; no key is passed through to the CLI as it is.

| Adapter | Command | Keys | Refused |
|---|---|---|---|
| `claude` | `claude -p --output-format stream-json --verbose --model M [--allowedTools T] --tools L --disable-slash-commands --permission-mode P --setting-sources S --strict-mcp-config`, prompt on stdin, in the work folder | `allowed_tools` (tool names only), `tools` (the list `L` of the built-in tools that load, each also in `allowed_tools`; default `allowed_tools`, `""` for none; no skill or slash command loads), `setting_sources` (`user`, `project`, `local`; default none; a named source hands its allow rules and hooks to the step, for the tools that load only), `permission_mode` (`default`, `dontAsk`, `plan`; always passed, default `default`, so that a setting source cannot set the mode; a runner that must edit files names `Edit` and `Write` in `allowed_tools`) | any `dangerously` flag, `bypassPermissions`, `acceptEdits`, `auto` and every other mode, `--settings`, `--mcp-config`, `--add-dir`, the keys `skills` and `slash_commands`, the tool name `default` (`--tools default` loads every built-in tool) |
| `codex` | `codex exec --json -C <folder> --ephemeral --ignore-user-config --ignore-rules -s <sandbox> -m M -`, prompt on stdin | `sandbox` (`read-only` or `workspace-write`; or `wrap`: no `-s`, in its build wrap only, see [codex build](#codex-build)), `require_commands` (`true` or `false`, default `false`; `true` makes a run with no command `UNAVAILABLE`) | any `--dangerously-*` flag (the wrap adds them in `sandbox = "wrap"`), `danger-full-access`, `--search`, `--add-dir`, `--oss`, `-c`/`--config`, `-p`/`--profile`, `--enable`, `--approve-for-me`, `--skip-git-repo-check` |
| `opencode` | `opencode run --format json -m local/<model>`, prompt on stdin, in the work folder; the config of the step in the env (`OPENCODE_CONFIG_CONTENT`, see [opencode](#opencode)) | `base_url` (`http` or `https`, a host, an optional port, then `/v1`), `edit` and `bash` (`allow` or `deny`) | the keys `webfetch`, `websearch`, `mcp`, `plugin`, `share`, `provider`, `agent`, `api_key`, `extra_args`; the value `ask` (the step has no terminal: it would hang); `--auto`, `--yolo`, `--attach`, `--port`, `--share`, `--agent`, `--dir`, `--file`, `--server` |
| `antigravity` | `agy --model M --output-format stream-json --disable-slash-commands`, in its wrap only (see [antigravity](#antigravity)) | `require_reads` (`true` or `false`, default `false`; `true` makes a run with no finished `read_file` `UNAVAILABLE`), `wrap` (required: a table with no `wrap` is a usage error) | the keys `dangerously_skip_permissions`, `api_key`, `extra_args`; any `dangerously` value or argument in the runner table and the command line |
| `fake` | the Python that runs the step, on `runner/adapters/fake_replay.py <script>` | `script` (a reply script: final text, counters, delay, exit code; relative to the repo root), `command` (optional) | none: it calls no model |

Config strings that reach a command line must match a strict pattern (no space, no shell metacharacter, no leading `-`). Before the CLI starts, a last guard refuses any argument that holds `dangerously` or a forbidden flag, and, when the CLI or the wrap is a `.cmd` or `.bat` shim, any character that cmd.exe acts on. A `.cmd` or `.bat` wrap also gets this check on the CLI path, because the CLI path is an argument of the wrap.

**The wrap.** Any runner table may have `wrap`, a list of strings: the step then runs `wrap` + the command of the adapter, in the work folder, so that the CLI runs inside a wrapper of the host (for example a script that starts a sandbox and execs the rest of its arguments). The first element is an absolute path (a leading `/`, or a drive letter on Windows) of the characters `A-Z a-z 0-9 . _ - /`; each other element matches the strict pattern above. An empty list, a wrong type or a bad value is a usage error. The counters record the wrap. A wrap that does not start gives `UNAVAILABLE` and names the wrap. For a Claude step on a Linux host, [scripts/wrap-step.sh](../scripts/wrap-step.sh) is a bubblewrap wrap ([wb/README.md](../wb/README.md#the-host)).

**The guard.** Any runner table may have `guard`, `true` or `false`; another value is a usage error. It is on by default for each adapter except `fake`, and the counters record it. The runner core makes no scan: `python -m runner.step` alone sends the work folder to the CLI as it is. The stage machine runs the secret scan before each step of a guarded runner ([wb/README.md](../wb/README.md#the-secret-guard)). On a host the stage machine also starts each run detached from the terminal, pushes the branch after a build and after a rework (the step itself never pushes), and ends an interrupted step after a reboot ([wb/README.md](../wb/README.md)).

## opencode

The adapter for a local model is opencode, not aider. opencode has read, search, edit and shell tools (a spec check runs the test suite), prints JSON events with the token counts of each step, is 1 linux-arm64 binary (it needs no node), and calls `/v1/chat/completions` of an OpenAI-compatible API. aider has no tool loop, commits by itself and prints its tokens as text.

The adapter writes the whole config of the step into `OPENCODE_CONFIG_CONTENT`: 1 provider `local` (OpenAI-compatible, `base_url`, no API key) and no other, the model, `edit` and `bash` from the runner table, `webfetch` denied, no MCP server, no plugin, share and autoupdate off. opencode also reads a project config. So `opencode.json`, `opencode.jsonc` or `.opencode/` in the work folder or in a parent up to the git top level (every parent when there is no git top level) is a usage error, and so is an inherited `OPENCODE_*` variable other than `OPENCODE_CONFIG_CONTENT`, which the adapter sets. The global config (`~/.config/opencode/`) and the auth file of opencode are in the home folder: the adapter does not check them. Run each opencode step in a wrapper with an empty step home ([process/sandbox.md](../process/sandbox.md)), so that no global config, key or plugin adds to the step. A `wrap` of an opencode runner must pass the environment on to the CLI: a wrap that clears it drops the config of the step.

## codex build

A Codex build runs with `sandbox = "wrap"` and `wrap = [".../scripts/wrap-codex.sh", "write"]`; with no wrap, another wrap or another mode the table is a usage error, and the command has no `-s`. That wrap with another sandbox is a usage error too, and the wrap exits 2 on a `-s` or `--sandbox` argument: it turns Codex's sandbox off. [scripts/wrap-codex.sh](../scripts/wrap-codex.sh) is a bubblewrap wrap of a Linux host, and it is the sandbox: it runs `codex exec --dangerously-bypass-approvals-and-sandbox -c web_search="disabled"` and `--disable` for each tool that reaches past the work folder (`apps`, `plugins`, `remote_plugin`, `browser_use`, `browser_use_external`, `browser_use_full_cdp_access`, `browser_annotation_api`, `computer_use`, `in_app_browser`, `image_generation`, `view_image`, `multi_agent`, `tool_suggest`, `skill_mcp_dependency_install`, `skill_search`, `hooks`, `goals`, `realtime_conversation`, `daemon_auto_start`, `in_app_chat`, `in_app_dictation`, `in_app_local_automation`, `in_app_updates`, `in_app_voice`, `plugin_sharing`, `workspace_dependencies`), right after `exec`, then the command of the adapter; the runner table and the command line of the adapter never hold the flags. The work folder is writable, the root read-only, and the prompt goes on stdin.

The sign-in is the Codex home of the builds, `$HOME/.config/workbench/codex-build-home` (mode 700, `auth.json` mode 600), which the owner signs in once with `CODEX_HOME=<that folder> codex login --device-auth`; it is never the home of a reviewer. The wrap binds it writable at `.codex` of the step home, so that a token refresh is kept, with `config.toml`, `.env` (Codex loads it into its environment), `skills/`, `plugins/`, `AGENTS.md` and `AGENTS.override.md` read-only on top (the wrap makes each one empty when it is missing). The step can read the sign-in. `AGENTS.override.md`, `GEMINI.md`, `.codex`, `.gemini`, `.agents`, `.agent`, `_agents` and `_agent` of the work folder and the inputs are masked; `AGENTS.md` stays and steers the CLI. The wrap replaces each value of `auth.json` and each token form (the `jwt`, `openai-key` and `google-*` classes of [scripts/patterns.txt](../scripts/patterns.txt), and `rt_...`) in the output with `<redacted>`.

`/wb-codex-bin`, read-only and first on PATH, holds only the CLI as `codex` and [scripts/codex-claude-shim.py](../scripts/codex-claude-shim.py) as `claude`: a self-review runs `codex exec --json --ephemeral --ignore-user-config --ignore-rules -s read-only` with the same tool-off flags and the model of the step, without `CLAUDE_CODE_OAUTH_TOKEN`, prints a Claude-like JSON result and appends 1 line to `.wb-nested.jsonl` of the step home, as the Neon shim does (`status` `null`, `quota` `false`). The step copies that log after the step (`NESTED_LOG`); a Codex build has no quota form, so any failure goes to the fallback.

## antigravity

The adapter for Gemini 4 Neon is the Antigravity CLI, `agy`, read-only as a reviewer, or as a builder. agy has no stdin form of the prompt and no permission mode for print mode, so the runner always runs it in [scripts/wrap-neon.sh](../scripts/wrap-neon.sh) (`wrap = [".../scripts/wrap-neon.sh", "read"]`, or `"write"]` for a build), a bubblewrap wrap of a Linux host. The wrap reads the prompt on stdin (at most 120,000 bytes) and runs `agy -p <prompt> --dangerously-skip-permissions` + the command of the adapter; the runner table and the command line of the adapter never hold the flag. The gate is the hook of the wrap, [scripts/neon-hook.py](../scripts/neon-hook.py), with [scripts/neon-hooks.json](../scripts/neon-hooks.json) as `hooks.json`. The wrap copies the 2 files to a folder of its own temporary folder, which the sandbox can not reach, binds `.gemini` of the step home onto itself, then that folder read-only as `.gemini/config`: a mount point can not be renamed, so the step can not move the hook aside or write its own, in both modes. agy 1.5.17 makes `.gemini/config/projects` at start and fails on a read-only `config`, so the hook folder holds an empty `projects` mount point, and the wrap binds `.agy-projects` of the step home (mode 700) writable on it as `.gemini/config/projects`: `config` stays read-only with the 2 hook files, and `projects` is a mount point too, so the step can not rename it. Both modes set `AGY_CLI_DISABLE_AUTO_UPDATE=true` and `DISABLE_AUTOUPDATER=1`: a step must not update the host CLI. The hook allows `read_file` (and the read tools of the CLI's list), `finish`, and `run_command` for 1 of `grep`, `find`, `ls`, `wc`, `cat`, `head`, `nl` with every path inside the work folder or its inputs, and denies the rest.

**Write mode** (`wrap-neon.sh write`, a build) is read mode but for 3 parts. The work folder is bound writable. The environment also has `WB_NEON_MODE=write`, and the redaction also replaces the Google forms (the `google-*` classes) of [scripts/patterns.txt](../scripts/patterns.txt), since a shell prints more than the sign-in files. And `/wb-neon-bin`, read-only and first on PATH, holds only the CLI as `agy` and a copy of [scripts/neon-claude-shim.py](../scripts/neon-claude-shim.py) as `claude`, so that a self-review runs Neon and no other host CLI; write mode needs `--model` in the command for the shim (the adapter gives it). The hook of write mode is an allow list by name: `read_file`, `view_file`, `grep_search`, `find_by_name`, `list_dir`, `run_command`, `write_file`, `edit_file` and `finish`; any other name is denied, a new tool of the CLI too. The sandbox is the bound: the shell can read the sign-in copies, `AGENTS.md` of the work folder steers the CLI, and the CLI's telemetry stays on.

**The shim.** `claude` takes the prompt from `-p`, the first other argument that is not the value of a known option, or stdin, ignores the other flags, and runs `agy -p <prompt> --model <model> --output-format json --dangerously-skip-permissions --disable-slash-commands` with `WB_NEON_REVIEW=1`, without `CLAUDE_CODE_OAUTH_TOKEN`, and with its own `GIT_` variables in place of the build's (no hooks, no fsmonitor, no optional index write, no pager, no global or system config, and `diff.ignoreSubmodules=all`, only a default: a `.gitmodules` can override it), and with `GNUPGHOME=/dev/null` (no `gpg.conf` of the step home). With `WB_NEON_REVIEW=1` the hook gives the read policy plus `git diff`, `log`, `show`, `status`, `merge-base`, `rev-parse` and `blame`, with no shell syntax and none of `--output`, `--ext-diff`, `--textconv`, `-c`, `-C`, `--git-dir`, `--work-tree`, `--exec-path`, `--submodule`, `--ignore-submodules`, `--show-signature` (in each abbreviation), and only when each git config entry that the build can write (local, worktree, global, the environment) is a key that runs no program, so that no fsmonitor, textconv, diff or filter driver, pager or alias of the repo runs, and only in a repo with no gitlink (a submodule) in its index or `HEAD`: a submodule has its own config, which the hook does not read; it wins over write mode. The config is checked before git runs, so in the wrap (pid 1 of `/proc` is `bwrap`, or `/proc/1` can not be read) the shim first freezes the sandbox: it sends `SIGSTOP` to each process but pid 1 and itself (the outer CLI too) and scans again until it finds no new one (at most 20 scans); after each scan it waits, at most 2 seconds, until each thread of each process that it stopped is in state `T` or `t` or gone. It takes an exclusive, nonblocking `flock` on its own file before the freeze, so that 2 calls at the same time can not stop each other; the wrap binds a read-only copy from its own temporary folder, not the file of the clone, so that 2 sandboxes never share the lock. It runs the CLI, then sends `SIGCONT` to each, also after an error, before it prints; no background job of the build can change the config in between. No lock, a process that it can not stop or that does not stop in the wait, or 20 scans, fails the call: no CLI run, exit 1 and the reason as the `status` of the nested line. The shim prints a Claude-like JSON result (`type`, `subtype`, `is_error`, `result`, `duration_ms`) and appends 1 JSON line for each call, a failed call too, to `.wb-nested.jsonl` of the step home: `time`, `seconds`, `exit`, `status` (of agy's result, else `null`), `quota` (`true` or `false`: a quota form on agy's stderr or in its result other than the response) and `code_review` (the last `CODE-REVIEW:` line of the result, else `null`). The step can write that file: it is evidence, not proof.

**After each wrapped step** (`<work folder>.step/home`, a `TIMEOUT` too) the step copies `.wb-nested.jsonl`, when it is a regular file, no link, of at most 1 MB, to `nested.jsonl` of the run folder, with each credential form (the `-key`, `-token`, `-secret` (the `google-*` classes too) and `jwt` classes of `scripts/patterns.txt`) replaced by `<redacted>`, and sums it. Each JSON line is parsed and its keys and string values are redacted as decoded, so a JSON escape hides no credential; a line with none keeps its bytes. A line with a repeated key, before or after the redaction, becomes `{"nested_note": "repeated key"}`, and a line that is not valid JSON (a trailing comma, an int past the digit limit, deep nesting) and holds a backslash becomes `{"nested_note": "not JSON"}`: each counts as 1 failed call. A line that is not JSON and holds no backslash is redacted as raw text. The step sums the copy in `counters.json` as `nested`: `{"calls": <lines>, "seconds": <sum>, "quota": <lines with quota true>, "failed": <lines with a non-zero exit or a status other than SUCCESS>}`. With no log `nested` is `null`; a log that it refuses also gives `null`, and `nested_note` says why. Then it deletes the 2 sign-in folders of the step home (`.gemini/antigravity-cli`, `.config/antigravity`), never through a link: a part of the path that is a link is left as it is.

**The quota stop.** A quota form (`RESOURCE_EXHAUSTED`, `Individual quota reached`) in the result event (not its `response`), on stderr, or a nested line with `quota` true makes the step `FAILED` with the reason `quota stop: <the first line with the form>` (`a nested call hit its quota` for a nested line alone), whatever its last line says, also at the time limit. A tool's `tool_info.output` is a quota stop only when it has a line that starts `AGY_ERROR: ` whose JSON has `status` `RESOURCE_EXHAUSTED`, the CLI's own error; the reason is still the first line of that output with the form. Agent text (the `response` too), tool parameters and the rest of a tool output (a `grep` or `cat` of a source) do not count: they may quote the form. `counters.json` of an `antigravity` runner has `quota_resets_at`: the end time plus the `Resets in` time of that line (ISO UTC, as `end`), else `null`.

The sign-in is the owner's subscription sign-in, never an API key: 2 files, mode 600, in `$HOME/.config/workbench/antigravity-home`. The wrap copies them, mode 600, into the step home, redacts each of their values in the output, and deletes the folder of each copy, with what the CLI wrote there, when the step ends (exit or TERM). A SIGKILL (the time limit of the runner) can not be trapped: the step then deletes the copies itself (above). A token that the CLI refreshes into its copy during the run is not among the values that the wrap redacts.

The stream (`--output-format stream-json`) has 1 JSON object on each line, keyed by `event`: `init`, `step_update` and `result`. The final text is `result.response`, else the last turn with text; `reply.txt` holds the text of each turn (the `text_delta`s of each `agent_response` step). The tokens come from `result.usage`, else, with no result event (a time limit, a crash), from the usage of the finished steps: input, output and cache read; the output count includes the thinking tokens, and the cache reads are apart from the input. Each run is 1 call at list price. `require_reads` counts the `tool` steps of `read_file` that reach `DONE`; the stream shows no call that the hook denied, so a denied call may still count.

## The adapter contract

An adapter is 1 module in `runner/adapters/` with 4 functions and 1 optional function:

| Function | Does |
|---|---|
| `validate(name, table)` | Checks the runner table: known keys only (`check_keys`), each value against a strict pattern (`check_value`). Raises `UsageError` for anything else, and by name for a setting that would widen the permissions |
| `program(table)` | The name of the CLI; the step finds it with `shutil.which` (which honours PATHEXT on Windows). Not found means `UNAVAILABLE` |
| `argv(table, exe, folder)` | The command line, built from known keys only. The prompt goes on stdin |
| `env(table, folder)` | Optional. The variables that the step adds to the environment of the CLI; the rest is inherited. Raises `UsageError` for a setting outside the table that would change the permissions |
| `parse(stdout, table)` | The output, parsed into a `Reply`: the final text, the token counters (`input`, `output`, `cache_read`, `cache_write`, each an int or `None`), the CLI's seconds, and 1 call for each model in the form of `cost.py` (`model`, `in`, `cr`, `cw5`, `cw1`, `out`) for the dollars |

It may set `FORBIDDEN_ARGS`, the arguments that the last guard refuses. The `codex` adapter has `NESTED_LOG`, as below. The `antigravity` adapter also has `check_quota(reply, stderr, nested)`, which sets `Reply.quota` from stderr and the nested log after `parse`, and `SIGN_IN_DIRS` and `NESTED_LOG`, the folders that the step deletes from the step home of a wrapped step and the log that it copies from there.

`parse` may set `Reply.unavailable` or `Reply.failed`, a reason: the run is then `UNAVAILABLE` or `FAILED`, whatever its last line says (after a time limit, still `TIMEOUT`).

The step does the rest for every adapter: the time limit and the kill of the process tree, the stdout and stderr files, the last-line match, the status, the dollars and `counters.json`.

## Add an adapter

1. Write `runner/adapters/<name>.py` with the 4 functions. Accept only the keys you need; refuse by name each setting that would widen the permissions; set `FORBIDDEN_ARGS`.
2. Add the name to `ADAPTER_NAMES` in `runner/config.py`, and 1 example `[runners.<name>]` table to `config/workbench.example.toml`.
3. Add the model of the example to `cost/prices.json` at the vendor's list price, with the source.
4. Write the tests with a fake CLI on PATH (`tests/runner_fakes.py`): the exact argv, the folder and stdin, the parse of a synthetic output, and 1 test for each forbidden setting.
5. Run `tests/fixtures/runner/echo.md` once on the real CLI and check that it gives `STEP: OK` and more than 0 input tokens.
