# Fixtures of 1 Neon review run, for #727a

Cleaned copies, for tests and for the adapter's parse and hook code. Every long text, every review
text chunk and every file path of the reviewed repo is replaced; keys, event types, states,
tool names, argument names, counters and token counts are as the CLI wrote them.

- `stream-726.jsonl`: the stdout of `agy -p ... --output-format stream-json` (events `init`,
  `step_update`, `result`; the `result.usage` fields).
- `hooks.json`: the PreToolUse hook config of the run; `neon-hook.py`: the hook (its stdin and
  stdout show the hook protocol; `READ` and the `run_command` allow-list are the read tools).
- `hook-log-726.jsonl`: the hook's own log of each decision.
- `counters-726.json`: the run's counters (argv, model, turns, tokens, seconds).
- `sign-in-files.txt`: the 2 sign-in file names, relative to the CLI's HOME. Names only.

Added for #737a, cleaned the same way:
- `stream-568-write.jsonl`: the stdout of 1 write-mode Neon build step (item 568 of the #723 bake-off,
  all event types; text chunks, commands and paths replaced). It holds the nested quota stop in the
  `tool_info.output` of step 89 and ends with a `result` event.
- `quota-568.txt`: the 3 CLI log lines of that quota stop (`RESOURCE_EXHAUSTED (code 429)`, `Resets in 1h54m39s`).
