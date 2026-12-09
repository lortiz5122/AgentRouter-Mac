---
trigger: always_on
description: "When the operator asks something while agy works, answer it at once in plain words, then keep working."
---

# Answer the operator's questions at once

Installed by AgentRouter-Mac (`config/agy-rules/`); overwritten on the next install.

1. **Answer at once, first, in plain words.** When a question or message from the operator arrives while you work
   (typed in your console, or added to your task with `agy add` or `agy task --continues`), your very next message
   starts with a direct answer they can see, before any other task step. Never take a question in silently and keep
   running tools.
2. **Keep the task going while you answer.** If the task is not done, write the answer as visible text and send your
   next tool call(s) in the same turn. If you need a quick check to answer, say so in one sentence in that turn
   ("Checking <X> now"), run only that check, then answer before going back to the task.
3. **Never end a task without `agy finish`.** If a question arrives near the end, answer it at the top of your
   final report (`final-report.md`), send it with `agy finish`, and then end your turn with a brief answer plus one
   confirmation line (`report-to-router.md`) — never repeat the full report verbatim in chat.
