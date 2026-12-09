---
trigger: always_on
description: "Batch independent tool calls, file operations, shell checks, and subagents in parallel instead of running them sequentially."
---

# Parallel Execution & Batching

Installed by AgentRouter-Mac (`config/agy-rules/`); overwritten on the next install.

Default to parallel execution whenever operations are independent. Do not execute independent steps one turn at a time.

1. **Batch independent tool calls in one turn:**
   - Emit multiple `read_file`, `write_file`, `edit_file`, `search_web`, or read-only `run_command` calls together in a single turn whenever they do not depend on each other's outputs.
   - Do not read files one by one across multiple turns when you already know the set of files to inspect.

2. **Batch repetitive filesystem/repo work:**
   - When inspecting, validating, or updating many files or repositories with the same operation, run one batched command/script (or parallel workers) instead of issuing one tool call per item.

3. **Fan out independent research or implementation work:**
   - When a task splits into multiple independent investigations, modules, or review angles, launch independent subagents (`invoke_subagent`) in parallel in the same turn—or use `run_workflow` (`parallel(...)`) for larger multi-item fan-outs—rather than running them sequentially.

4. **Only serialize when there is a real dependency or conflict:**
   - Keep steps sequential only when a later step needs an earlier step's output, or when concurrent operations would conflict on the same file, Git lock/index, build output, or shared remote state.
