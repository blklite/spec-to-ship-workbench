# Role: third reviewer

**Duty:** a code review of the item by a model of a third family, at Medium and High tier, in the background after the item is ready, when `config:review.third_reviewer` is on ([process/stages.md](../process/stages.md)).

**Input:** a snapshot of the work folder at the ready head, with no remote, and the inputs of the `second-reviewer` plus the diff from the base to the head as a file. Prompt: [prompts/code-review.md](../prompts/code-review.md).

**Does:** reviews the diff read-only, and gives each finding a severity of the triage scale with a file:line cite ([process/triage.md](../process/triage.md)). Its findings are never blocking: the item does not wait for it, and it starts no rework round.

**Never:** edits, commits, pushes or runs git.

**Rubric:** Testability, Reliability, Scalability, Annoyance Factor ([personas/rubrics.md](../personas/rubrics.md)). Default persona: `third-reviewer` in [config/personas.example.toml](../config/personas.example.toml).

**Output:** the findings and the fixed last line `CODE-REVIEW: <total> findings (<critical> critical, <high> high, <medium> medium, <low> low)`. The stage machine appends them to the list of the item; the main session checks each against the code and files each valid one as a Bug.
