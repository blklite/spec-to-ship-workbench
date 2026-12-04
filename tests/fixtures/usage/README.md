# Captures of the 3 quota sources

Cleaned copies of 1 real sample of each source of ruling A, captured on the runner host on
2026-11-22, for the tests of `wb/usage.py`. Keys, event types, window names, numbers and reset
times are as the tool wrote them. No test may read the real sources.

- `claude-rate-limit-event.jsonl`: 1 `rate_limit_event` line of a Claude step stream
  (`runs/<step>/stdout.txt` of a workbench item; all 965 such lines on the host have this
  shape). Only the weekly window `seven_day` is in `unifiedWindows`; no stream gives the 5-hour
  window, so it is `not reported`. Cleaned: `uuid` and `session_id` replaced by fixed
  fake uuids. The capture does not say if `utilization` (`0.06`) is a fraction or a percent.
- `codex-rate-limits.jsonl`: the `rate_limits` object of the newest `~/.codex/sessions/**/*.jsonl`
  event that has one (an `event_msg` of payload type `token_count`), with the event `timestamp`,
  `type` and `payload.type`. `primary` is the 5-hour window (300 minutes), `secondary` the weekly
  one (10080 minutes); `resets_at` is epoch seconds. Cleaned: every other field of the event
  (the token counts in `payload.info`, the line `ordinal`) is left out.
- `antigravity-usage.json`: the stdout of 1 run of `agy -p "/usage" --output-format json` with
  `HOME` set to the Antigravity home (0 tokens). Per bucket: `window` (`weekly`, `5h`),
  `remaining_fraction` (used = 1 - remaining) and `reset_time` (UTC, ISO 8601). The
  `Gemini 4 Argon` group has a weekly bucket only. Cleaned: nothing needed replacing; the output
  has no email, account id or path (`conversation_id` is empty; bucket ids are names the CLI
  gives). No file of that home was read.

Each file passed `scripts/secret-scan.sh --message` with the workbench denylist.
