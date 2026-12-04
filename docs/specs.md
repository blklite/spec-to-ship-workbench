# The spec format

A spec is the input of the workbench: 1 Markdown file for each item under `specs/` (the folder is `specs.home` in the config). A wiki home is optional; if you keep specs on a wiki, the work item links to the page and the run copies it into its folder at the start.

## The 8 KB limit

A spec is at most **8 KB** (`specs.max_kb`). The intake step enforces it. Long specs cost more to build: the cost of an item follows the precision of its spec, not its length. A spec holds no run log, no report and no prompt; those go to the work item and the run folder. A spec has no versions: an amendment replaces the text, and git keeps the history.

## Sections

```markdown
# <Title>

**Status:** <Draft | Ready for the spec check | Checked>. **Work item:** <link>.
**Tier:** <Low | Medium | High> (<why>). **Size:** <Small | Medium>, $<dollars>, <hours> hours, <rounds> rework rounds.
**Tests that the item can retire:** <list, or none>.
**Live steps:** <none, or the live steps>
**Needs on the host:**
- <thing> (<kind>), on <host> as <user>: <read-only proof command>
**Value:** <1-10> <time | money | risk | family | platform> - <reason>

## Story

As a <role>, I want <capability>, so that <outcome>.

## Rulings

<The owner's answers to the questions of the intake and the spec check, 1 line each.>

## Acceptance criteria

1. **<Name>.** <What must be true.> *Proof:* <the test or check that proves it>.
2. ...

## Non-goals

<What the item does not do, including the obvious neighbours.>

## Checks (<tier> tier)

<The checks of the tier that apply, and any extra check.>
Earlier tests unedited, except the tests that pin a value this spec changes: the builder updates only those, as `process/decision-rights.md` ("A pinned value in a test") allows, in 1 separate commit, and names them in the PR.

## Delivery

<What happens after the checks: the branch, the pull request, the merge and the live steps, and which approvals cover them.>
```

## Rules

- Each AC has a *Proof*: a test or a check that fails when the AC is not met.
- A spec has no open question: the intake refuses a `## Open questions` heading, and `TBD` or `TODO` as a whole word, outside code.
- The header may name the repository of the item with the word `Repo:` (for example `Repo: the widget repo.`). It is for the reader only: the intake does not require it or read it. The repository that the workbench uses is the `--repo <name>` of `wb intake` (the `repo` of the tool `wb_intake`), a name from `[repos]` in the config; with none, the item uses the origin of the runner clone. An unknown name is refused, a new repository is refused while the work folder of the item exists, and the owner deletes a wrong work folder by hand.
- The tier follows the owner's tier table ([process/checks-by-tier.md](../process/checks-by-tier.md)); the size and its limits follow [process/budget.md](../process/budget.md).
- The `**Live steps:**` line says if the item has a live step: a write to production or to what the users see (a routine deploy of the runner is not one). Write `none` and nothing else on the line, or the steps. The intake does not require it: an old spec with no `**Live steps:**` line counts as unknown. At the merge record, `wb` marks a Low or Medium item Done-due only when each such line outside code is `none` ([wb/README.md](../wb/README.md), `record`).
- When `**Live steps:**` is not `none`, add `**Needs on the host:**` directly after it; a spec with `none` leaves the list out. The list names each thing the change needs on the live host (module, schema, unit, path, outside-service setting), each with a read-only proof command. Each command names its host and its user, and that user can read each path in the command. An outside-service setting that the step needs has a read-only proof that it exists on the account, and where 2 values must be equal the proof compares them. 1 AC of the spec is a smoke run on the host after the deploy, with its command, host, user and expected result. Each block of live-step text that a session writes for the owner names its host and user.
- The list of tests that the item can retire is the only approval to remove a test ([process/decision-rights.md](../process/decision-rights.md)).
- An open question that passes the test of the decision rights goes in an optional section `Decided for you` after Rulings, with the choice and 1 reason line, not under Rulings ([process/decision-rights.md](../process/decision-rights.md), "The open questions of an intake").
- Before intake, run the spec lint ([prompts/spec-lint.md](../prompts/spec-lint.md)) on the draft spec with a read-only subagent against the base checkout, and resolve each issue before `wb intake`.
- The spec check (stage 2) reads the spec as written; a gap it finds becomes a question for the owner or a note for the builder, and an answer becomes a line under Rulings.
- For a High tier item, the main session writes the answers to the spec check in a last `## Answers to the spec check` section, after the approved text, so that the owner's high approval of the spec stays valid at the new intake. With `wb answer` at a spec-check stop, `wb` appends that section itself, and the approval stays valid with no new intake.

## Value

Every spec states the item's Value on its own line:

`**Value:** <1-10> <time | money | risk | family | platform> - <reason>`

The reason must be non-blank (the first 200 characters are kept, inline code included). The last line starting with `**Value:**` outside code wins, anywhere in the spec, so a High tier item can amend its Value in an appended section and keep its approval.

| Points | Rubric |
|---|---|
| 1-2 | cosmetic, or a small help for 1 person |
| 3-4 | removes a repeated small manual step, or fixes a fault that someone works around |
| 5-6 | saves about 1 hour a week, or fixes a fault that the family or another user sees |
| 7-8 | removes a class of failure or wait, or a feature that the family or another user uses each week |
| 9-10 | removes a risk of loss (data, money, a secret), or unblocks many later items |

The main session estimates the Value when drafting the spec. The owner can correct it by running a new `wb intake` with an updated `**Value:**` line (or by appending a new `**Value:**` line for a High tier item). Two weeks after the merge, the main session runs `wb record <id> value-check --points <1-10> --note <text>` to record the realized Value (2 weeks gives the change time to show its effect).
