---
description: Start 1 rework round of a ready item
argument-hint: <item id> <the findings to repair>
allowed-tools: mcp__plugin_workbench_workbench__wb_status, mcp__plugin_workbench_workbench__wb_rework
---

Start a rework round of the item in $ARGUMENTS.

1. The first word of the arguments is the item id. The rest is the text for the rework step: the findings to repair. If either is missing, ask the owner.
2. Call the tool `wb_status` for the item. Continue only if the item is ready at delivery.
3. Call the tool `wb_rework` with the id and the text. Do not write the text yourself, and do not shorten or change the words.
4. Report the result of the tool in 1 line, and stop. Do not start the run: it is a separate command.

Use no other tool.
