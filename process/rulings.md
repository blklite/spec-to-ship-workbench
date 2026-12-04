# Ruling numbers

Ruling numbers identify owner rulings recorded in specs (for example, `New: Q<n> A` on 1 line under `## Rulings`). No 2 specs may share a ruling number.

## Claiming a ruling number

The claim stays with the main session; `wb` writes nothing to the wiki.

Before a spec declares a new ruling number:

1. Read the counter block of the plan page with `plan_page_read`.
2. Take the next number (or consecutive range of numbers) from the counter.
3. Write the updated counter with `plan_page_write` and the page digest (`expected_page_digest`).

Because `plan_page_write` checks the page digest, 2 concurrent sessions cannot claim the same number: the second write fails. When the write fails, read again and claim from the updated counter.

## Checking at intake

When `config:intake.ruling_check` is set, `wb intake` runs that read-only command list (with no shell and the spec path appended, 60 s timeout) after the spec passes all format, state and repository checks.

When `config:intake.ruling_check` is unset or empty (`[]`), `wb intake` prints `NOTE: no ruling check is configured` on stdout before `WB: INTAKE OK` on a passing spec and proceeds.

## Exit codes and failures

Once `config:intake.ruling_check` is set, intake fails closed: any non-zero exit, start failure or timeout stops intake (`WB: INTAKE REFUSE`, exit 1) and writes no item state, tracker item or intake event.

| Outcome | Meaning | What to do |
|---|---|---|
| Exit 0 | Ruling numbers are valid | Intake proceeds normally |
| Exit 1 | A declared or cited ruling number conflicts with another spec or is at or above the live counter | Read the check's output lines, fix the spec (claiming a fresh number if needed), and run intake again |
| Exit 2 (or other non-zero exit) | Usage error, missing file or missing counter in the plan page | Fix the command, arguments or local plan copy on the runner host before retrying intake |
| Missing command | The configured command could not be started | Verify the command path and permissions on the runner host |
| Timeout (60 s) | The check did not finish within 60 s | Inspect the script and host health before retrying intake |

## Keeping the plan copy current

The runner host does not read the wiki directly; the operator keeps a local copy of the plan page current (for example, a nightly wiki export pushed to a repository and pulled on the runner host). A stale copy fails safe only for numbers below the old counter: numbers claimed after the last sync may appear unallocated until the copy is refreshed.

Because intake fails closed once configured, enable the check in this order:

1. Put the repository clone and the local plan copy on the runner host.
2. Run a manual check against 1 spec on the runner host and confirm it exits 0.
3. Only then set `config:intake.ruling_check` in the local config.
