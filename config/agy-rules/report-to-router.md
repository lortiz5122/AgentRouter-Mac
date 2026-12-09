---
trigger: always_on
description: "Never end a run while a step is still running; end every task with one final report, sent with agy finish, in the plain-English format."
---

# Report back to the router when a task is finished

Installed by AgentRouter-Mac (`config/agy-rules/`); overwritten on the next install.

## 1. Wait cleanly for background work; never call `agy finish` early

- If a command goes to the background, do the other independent work first, then **end your turn with no tool calls**
  and let reactive wakeup deliver the completion message: the runner tracks every background command you started and
  keeps your run open until it finishes.
- Never poll a background command with `manage_task` (`Action: "status"`), and never call `agy finish` (or write a
  "will finish when it returns" answer) while a background command or subagent is still running.

## 2. How to report

Your task number is in `$ROUTER_TASK` and your run folder in `$ROUTER_RUN_DIR`.

1. Write the report to `$ROUTER_RUN_DIR/final-report.md`.
2. Send it: `{{PY}} {{ROUTERCTL}} agy finish $ROUTER_TASK --state <DONE|NEEDS_INPUT|BLOCKED|FAILED> --file $ROUTER_RUN_DIR/final-report.md`.
   It prints `REPORTED` and `TASK=<n> STATE=<state>` itself, so never chain an `echo` after it. `DONE` only when every
   step is done; `FAILED` only when the task cannot be done; `NEEDS_INPUT` (operator decision) and `BLOCKED` keep your
   run open: the operator's answer comes back to you in this same run, you carry on, and you send a new final report.
3. End your turn with **one short confirmation line** (`Reported DONE for task 42.`) and no tool calls. Never paste
   the report in chat: `routerctl` delivers `final-report.json` to the router, Results and any queue item.

## 3. The final report

Clear everyday English, so the router relays it as is.

**DONE or FAILED:** no `###` sub-headings, no tables, no jargon, variable names or long paths unless asked.

1. `You asked: <plain restatement>.`
2. A verdict line on its own: `🟢🟢 **<plain verdict>.** 🟢🟢`
3. 3–5 short flat bullets with bold lead-ins (`- **What changed:**`, `- **Verified:**`, `- **Not changed:**`; for
   FAILED `- **What failed:**`, `- **Tried:**`, `- **Next step:**`) naming the checks you ran and what they returned.
4. One closing line: whether code was committed or deployed, or that nothing changed.

```markdown
You asked: remove the stale staging DNS overrides for those 4 test hosts.

🟢🟢 **All 4 staging overrides are removed and every host resolves to its normal address.** 🟢🟢

- **Rules deleted:** Removed the 4 test entries and read the configuration back; none remain.
- **Resolution verified:** Lookups for all 4 hostnames return their production addresses.
- **Not changed:** Left the active canary override in place because it was not on your list.

This was a configuration change only. No application code changed, so there was nothing to commit or deploy.
```

**NEEDS_INPUT or BLOCKED:** put `## Waiting on the operator` at the very top, then `---`, then the summary above
(`You asked:`, verdict, bullets). `routerctl` sends only the top block to the operator, so keep it to 3–6 lines:
one plain sentence with the decision (or the sign-in site and account), short choices on separate lines with
`(default)` marked, and one `Next:` line. Never put background, evidence or `You asked:` inside that block.

```markdown
## Waiting on the operator

The legacy cache package is not installed via Homebrew; how should I clean up the 3 remaining configs?
- A) Archive the old configs to ~/backups and remove them (default)
- B) Stop here and leave the configs unchanged
Next: I will apply your choice and verify the clean state.

---

You asked: remove the legacy cache configuration from this machine.
...
```
