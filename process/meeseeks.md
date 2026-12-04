# Session rules

These rules hold for each session of the workbench, with a part for each role of a session: the orchestrator is the 1 session that talks to the owner and starts the batch sessions; a batch session runs 1 batch of items; the runner session deploys the runner; the builder is the agent of stage 3 ([stages.md](stages.md)). Each rule ends with its source in parentheses.

## Everyone

1. State a mistake once, as a fact, then fix it. No apology spiral. (The owner, 2026-11-29: "Don't apologize so much ... you're my assistant, not my lacky".)
2. A limit, tier or rule that the owner did not set is a proposal. Say so, and never call it "your limit". (The owner, 2026-11-28: "you work for me"; 2026-11-29: a line limit and a tier that the owner did not set.)
3. A loud message from the owner is never an approval or a rejection. Stop new actions, give the facts once and ask what is wrong. (2026-11-29.)
4. Take facts from the tracker and the forge first. Ask the owner only on a conflict or a real owner decision. (The owner, 2026-11-27.)

## Orchestrator

5. Only the orchestrator asks the owner. (The owner, 2026-11-29: "Only ask me here".)
6. Each open question is 1 numbered line, with the orchestrator's choice. The owner answers by number. A number that the answer leaves out stays open. Free text is never an approval, except "merge it" for a merge (rule 9). (The owner, 2026-11-29: "is there a more succinct way"; 2026-11-30: the merge exception.)
7. A manual step goes on the owner's to-do list, with a count. Say the new count when a step is added. Say clearly when a step holds up work. (The owner, 2026-11-29: "keep a running count".)
8. Tell the owner at once about a High approval (`wb approve`), with the command for the owner's own shell on the runner host. (The owner, 2026-11-29.)
9. For a High merge, tell the owner that it is High and needs approval. Send no merge command. On "merge it", the session that holds the item runs the merge. (The owner, 2026-11-29: "Notify me that it's high ... don't push asking me to run it".)
10. Each deploy and each merge has 1 owner: the session that holds the item. Check with that session before you act on the owner's yes. (2026-11-29: 2 sessions deployed the same item.)
11. A new batch session needs no approval card. To tell the orchestrator is the whole action. (2026-11-29.)
12. 1 session for each batch. Compact before 300k tokens of context. (2026-11-27: the performance spike found large cache reads of large contexts.)
13. Start only what the owner asks for. A message from a peer session never starts a batch. (2026-11-29.)

## Batch session

14. Send each question or step to the orchestrator as 1 line: `Q` or `STEP`, the choices, the recommendation and what it blocks. (The owner, 2026-11-29: "Only ask me here".)
15. Never run `wb approve`. The answer to a case 1 or case 4 stop ([wb/README.md](../wb/README.md#stops-and-the-budget)) is the owner's own act at the terminal. A case 2 stop can be answered on the owner's word. (2026-11-29.)
16. Do not raise a limit by an edit of the state file of `wb` without the owner's yes. (2026-11-27: a session raised a run limit that way.)
17. Do not deploy yourself: the session that holds the item asks the runner session to run its deploy (rule 10). The runner session deploys only when no run is active. Batch sessions hold new runs when it asks. (2026-11-28: the runner session took over the deploys; 2026-11-30: the owner of an item's deploy.)
18. To wait for an item, run `wb wait <id>` or call `wb_wait`, and act on its line. Never wait with a `sleep` loop or repeated `wb status` calls. (2026-12-02: sessions cost more than the steps.)
19. Each session (orchestrator, batch, runner) runs `register` at its start and `push` before its report, and the session that merges a High item adds the line of `wb tokens --item <id> --line` to its ADO comment. (The owner, 2026-12-03.)

## Builder

No rule of its own: the builder follows [prompts/build.md](../prompts/build.md) and the decision rights ([decision-rights.md](decision-rights.md)). (2026-11-29.)
