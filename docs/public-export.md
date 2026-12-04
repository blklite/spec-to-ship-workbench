# The public export

`scripts/public_export.py` makes the public tree of 1 commit of this repo, scans it, runs its tests on request and writes a release note. It never sends anything: it runs no network command and no git command that writes to a remote. The publish of the result is a separate step of the owner, for that exact release.

## Use

```sh
python3 scripts/public_export.py --commit <rev> --out <dir> --version <x.y.z> \
    [--config F] [--private F] [--last <dir>] [--note F] [--tests]
```

- `--commit`: the commit to export. The script reads its tree with `git archive` in the repo that holds the script, never the work tree. The execute bit of a file stays.
- `--out`: the folder of the result. It must be missing or empty; a trailing `/` does not count.
- `--version`: the release, `x.y.z`. The `[[version]]` rules write it.
- `--config`: the rules (default `config/public-export.toml` of the repo that holds the script; a path you give is read from your working folder). The config and `scripts/secret-scan.sh` come from the work tree, so an older commit is exported with the current rules.
- `--private`: the private file (default `export.private_file` of the config).
- `--last`: the folder of the last release, for example a clone of the public repo; its `.git` is skipped. With none, the note lists every file as added.
- `--note`: the release note (default `<dir>.release.md`, beside `<dir>`). It must not exist and must not be inside `<dir>`.
- `--tests`: run `python3 -m pytest -q -p no:cacheprovider` in a git copy of the result, with the Python that runs the script and `PYTHONDONTWRITEBYTECODE=1`, for at most `export.test_seconds` (default 1800).

The script builds the result in a temporary folder and deletes that folder at the end of each run. It writes `<dir>` and the note last: it builds both beside their targets and moves them in, each only if its target is still free. On a failure `<dir>` is as found and there is no note.

## Exit codes

| Exit | Meaning | `<dir>` | Note |
|---|---|---|---|
| 0 | Done: prints `texts.done` | the result | written |
| 1 | An error: 1 stderr line `EXPORT ERROR: <what>` | as found | none |
| 2 | A scan hit: 1 line `SCAN HIT <path>:<line> <class>` for each hit (line 0 is the path itself; each matched span of the path, and each part between slashes that `secret-scan.sh` flags with its own patterns and `WORKBENCH_DENYLIST` words, shows as `<redacted>`, a control character is escaped), then `texts.stop_scan`. No test runs | as found | none |
| 4 | A test failed: pytest's output on stderr, then `texts.stop_tests` | the result | none |

The errors: a bad `--commit`, a `--version` that is not `x.y.z`, a `--last` that is not a folder, a `--note` inside `<dir>` (symlinks resolved) or equal to it, or that exists (a dangling symlink too), an `<dir>` that is a file or is not empty, a private file that is missing, that a group or other user can read, or that is in the commit at its own path, a bad rule (a bad regex or replacement, an unknown table or key, a value of the wrong type; a replacement is checked against its regex when the file loads, so a rule whose glob selects no file is checked too), a `[[version]]` file that is not in the result, `scripts/secret-scan.sh` missing or with an exit other than 0 or 1 (for example a `WORKBENCH_DENYLIST` that names a missing file), pytest missing, tests that run longer than `export.test_seconds`, and a disk or folder error (its reason and path). A rule error names the file and the kind and number of the rule, never its value.

## Rules

`config/public-export.toml` holds every rule; the code holds none. The kinds run in this order:

1. `[[exclude]]` (`glob`): the file, or each file under the folder, is not written.
2. `[[clear]]` (`glob`, `keep_header`, default `true`): the file keeps its leading lines that start with `#` or are empty, and drops the rest; with `keep_header = false` it is empty.
3. `[[replace]]` (`glob`, `regex`, `replacement`, `multiline`, default `false`): a Python regex and its replacement (`\1` names a group). It runs on each line, or with `multiline = true` on the whole text with `re.M`. The rules run in file order.
4. `[[version]]` (`file`, `regex`, `replacement`): `{version}` in the replacement is the `--version` value, with `re.M`.

A glob matches the path from the top of the tree: `*` stays inside 1 folder, `**` crosses folders, and a glob that names a folder covers each file under it. A rule with 0 matches does not stop the export: the note lists it under "Rules with no match". The count of a rule is its substitutions, or its files for `[[exclude]]` and `[[clear]]`.

The public rules cover 3 edit kinds: the tracker and ruling refs of comments, docstrings and texts (a ref in brackets, a ref after "of", a ref with its acceptance criteria at the start of a text, a ruling with its colon, a bare ref of 3 or more digits after "of" or at the start of a comment), the private-only files (the reference items, the rows of their recorded runs, the commit list of the known message hits), the tests of the reference items (each check of a named item holds only when its folder exists), and the version fields. A test that asserts a text with a ref form that the code prints gets that value split into 2 string literals, so the strip rules leave it whole. A test value of a private IPv4 range takes the documentation range of RFC 5737.

`[[scan]]` rows (`class`, `regex`) are the scan of the result. The shipped rows find the tracker ref forms (the tracker name with a number, an item number, a number in brackets), the ruling form (a ruling number with its answer letter) and the private IPv4 ranges 10/8, 172.16/12 and 192.168/16; an address may end a sentence, but a longer dotted number such as a version is no hit. `scripts/secret-scan.sh` covers emails, tailnet hosts and 100.64/10. A bare number after `#` is not scanned: a test value has the same form. No row matches its own text in the config.

`[texts]` holds each text of the note and the 3 result lines, with these defaults: `note_title` "Release {version}", `note_commit` "Main commit", `note_files` "Files against the last release", `note_rules` "Rules", `note_no_match` "Rules with no match", `note_scan` "Scan", `note_tests` "Tests", `added` "added", `changed` "changed", `removed` "removed", `none` "none", `scan_clean` "no hit", `tests_not_run` "not run", `tests_counts` "{passed} passed, {failed} failed", `done` "EXPORT OK: {out} - note {note}", `stop_scan` "EXPORT STOP: {count} scan hits", `stop_tests` "EXPORT STOP: tests failed - {failed} failed, {passed} passed". `[export]` holds `private_file` and `test_seconds`.

## The private file

A rule that would name a private word goes in the private file only, never in the repo. The default path is `~/.config/workbench/public-private.toml`, outside the repo; the script refuses a file that a group or other user can read (`chmod 600`). [config/public-private.example.toml](../config/public-private.example.toml) shows each kind with invented values:

- `[[exclude]]` and `[[replace]]`, as in the config; they run after the public rules of the same kind;
- `names`, a list of literal terms. The scan stops the export when a term is in a file text or a path of the result, case-insensitive, with the class `private:name:<k>` (the number of the term, never the term). Give each name a replace rule too.

## The scans

After the rules the script writes the result to a temporary git repo with 1 commit, each file added with force so that a `.gitignore` of the result hides none, and runs:

1. `scripts/secret-scan.sh` on that repo, with `WORKBENCH_DENYLIST` passed through;
2. its own scan of each file text and each path for each `[[scan]]` regex and each `names` term.

A hit prints its place and class, never the text. The release note is scanned the same way (`secret-scan.sh --message` and the own scan) twice: before the tests, with all that is known then (the headings, the files added, changed and removed, the rule lines), and in full before it is written. A hit in the note lists the line of the note.

## The release note

On exit 0 the note gives the version, the full commit, the files added, changed and removed against `--last`, the count of each rule (`<source> <kind> <number>: <count>`), the rules with no match, the scan result and the test result.

## Against v0.2

The export of the v0.2 base commit `eae3262` with the public rules and a 0600 copy of the example private file, compared with the v0.2 tree `55b8514`. Each file that differs, with the reason. "Case": v0.2 starts the text after a removed ref with a capital letter; the rules keep the letter that followed the ref. "Private word": a word that only the owner's private file covers.

| File | Reason |
|---|---|
| `README.md` | v0.2 prose rewrite: the status line and the table of folders |
| `config/workbench.example.toml` | v0.2 prose rewrite of comments; private word: a city and its zone in an example; v0.2 example values of the notify table |
| `docs/prompt-cache.md` | v0.2 prose rewrite: the measured figures became an invented example |
| `docs/rule-map.md` | v0.2 prose rewrite: the source column became a topic column |
| `process/stages.md` | private word: a person in a check name |
| `pyproject.toml` | v0.2 prose rewrite of the description (the version field is the same) |
| `reference/README.md` | v0.2 addition: the "Add your own item" section |
| `reference/results.md` | v0.2 prose rewrite of the intro line (the rows go by rule) |
| `scripts/known-message-hits.txt` | v0.2 also cut the comment line of the first entry; the clear rule keeps every leading comment line |
| `tests/test_plugin.py` | case |
| `tests/test_process.py` | v0.2 rewrite of the rule-map test, with the rule-map rewrite |
| `tests/test_prompts.py` | case |
| `tests/test_reference_items.py` | v0.2 rewrote each test as a loop over the folders that exist and dropped the checks of the 2 named items; the rules keep each test and make each check of a named item hold only when its folder exists |
| `tests/test_roles.py` | case |
| `tests/test_runner_claude.py` | case; v0.2 prose rewrite of a docstring |
| `tests/test_runner_codex.py` | case |
| `tests/test_runner_commands.py` | case |
| `tests/test_runner_config.py` | case |
| `tests/test_runner_counters.py` | case |
| `tests/test_runner_docs.py` | v0.2 wrote new docstrings where the ref was the whole text; the rule writes "The checks of" and the criteria |
| `tests/test_runner_echo.py` | as `tests/test_runner_docs.py` |
| `tests/test_runner_lastline.py` | case |
| `tests/test_runner_opencode.py` | the private-IP rule: v0.2 kept the test address |
| `tests/test_runner_reference.py` | v0.2 dropped the line-break test of the 2 named items; the rules keep it, over the item folders that exist |
| `tests/test_runner_step.py` | case |
| `tests/test_runner_timeout.py` | case |
| `tests/test_runner_wrap.py` | case |
| `tests/test_secret_scan.py` | private word: private project folders in a test value |
| `tests/test_wb_answer_time.py` | case |
| `tests/test_wb_approve.py` | case |
| `tests/test_wb_budget.py` | case |
| `tests/test_wb_deliver.py` | private word: a person in a check name, a city and its zone |
| `tests/test_wb_diff_size.py` | case |
| `tests/test_wb_docs.py` | v0.2 example values of the notify table, with `config/workbench.example.toml` |
| `tests/test_wb_guard.py` | v0.2 prose rewrite of 2 comments and a test address |
| `tests/test_wb_mcp.py` | case |
| `tests/test_wb_notify.py` | private word: a city and its zone, and the times that follow from it |
| `tests/test_wb_pages.py` | private word: a product; v0.2 renames of a test name and a card title |
| `tests/test_wb_prompt.py` | case |
| `tests/test_wb_pull.py` | case |
| `tests/test_wb_push.py` | case; v0.2 prose rewrite of a docstring that started with a ref |
| `tests/test_wb_repos.py` | case |
| `tests/test_wb_run.py` | case |
| `tests/test_wb_stops.py` | case |
| `tests/test_wb_theme.py` | private word: a product; a v0.2 rename of a test name |
| `tests/test_wrap_step.py` | case; v0.2 prose rewrite of a comment |
| `wb/README.md` | private word: a product; v0.2 addition: "The commands of deliver" |
| `wb/deliver.py` | private word: a person in a check name |
| `wb/pages.py` | private word: a product, a city's zone; v0.2 rename of a card title and a comment |
| `wb/theme.py` | private word: a product; v0.2 prose rewrite of the docstring |

### Tests at the main export

The export excludes no test and removes no assert. The rules change 3 test files of main, so that they pass in a copy with no reference item and no tracker ref:

- `tests/test_reference_items.py`: a check of a named item holds only when the folder of that item exists; the list of named items is cut to the folders that exist.
- `tests/test_runner_reference.py`: the line-break test runs over the item folders that exist instead of a list of named items; with none, pytest skips it.
- `tests/test_wb_spec_checks.py`: the docstring of `wb/spec_checks.py` names the gate changes as numbers with no tracker name and no `#`, and the test pins the same numbers, so it keeps each of its 7 pins.
