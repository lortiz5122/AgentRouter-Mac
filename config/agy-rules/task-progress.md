---
trigger: always_on
description: "Display live task progress with update_steps in every agy CLI window on every task without adding extra turns, keeping active work in_progress until strictly final-report.md + agy finish."
---

# Live task progress in every agy window

Installed by AgentRouter-Mac (`config/agy-rules/`); overwritten on the next install.

Every `agy` task — including short 1–3 step lookups and quick fixes — MUST display and maintain the live `update_steps` progress checklist in the CLI window, **always in parallel with real tool calls so it adds zero extra turns**:

1. **Turn 1 (required):** Call `update_steps` in parallel with your very first tool call(s) — never as a standalone turn. Provide short, plain-English imperative step titles (2–6 words each; 2–3 steps for a quick lookup, 3–8 for multi-step work), with the active step(s) marked `in_progress` and the rest `pending`.
2. **Keep active work `in_progress` (never collapse early):** Whenever ANY check, query, verification, edit, test, install, push, build, or cleanup call is running (or could background or take several seconds), keep the active step marked `in_progress`. **Never** mark all steps `done`/`skipped` in the same turn as a network, API, verification, build, MCP/browser cleanup (`close_page`, `close_tabs`), non-report `write_file`, or combined verify+finish command — clearing every step causes the CLI progress widget to collapse while work is still executing.
3. **As you advance:** Whenever you finish a step and move to the next, call `update_steps` in parallel with the next step's tool call(s), marking completed steps `done` and the newly active step(s) `in_progress`. Run any cleanup (such as closing browser tabs) or secondary file writes in the preceding turn while the active step is still `in_progress`.
4. **Final turn only (zero trailing turns):** Mark every step `done` (or `skipped`/`failed` only if a step truly ended that way) **only** when all checks, edits, verifications, and cleanup have already completed and the **only** other tool call(s) in that turn are strictly the fast local `$ROUTER_RUN_DIR/final-report.md` write + `routerctl.py agy finish` (never alongside MCP calls, extra `write_file` paths, or extra shell commands). Never spend a standalone turn only to call `update_steps` or only to mark steps `skipped` on an early exit.
