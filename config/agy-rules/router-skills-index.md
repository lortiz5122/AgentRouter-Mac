---
trigger: always_on
description: "Keep always-on rules compact and store narrow topic procedures as on-demand skills so critical rules stay inside agy's rules budget."
---

# Topic methods live in on-demand skills

Installed by AgentRouter-Mac (`config/agy-rules/`); overwritten on the next install.

Always-on rules share `agy`'s 20,000-token rules budget; over budget, `agy` silently demotes rules to file pointers.
Keep narrow single-topic procedures as on-demand skills in `~/.gemini/config/skills/` and read the matching skill
before running that workflow:

- `swarm-under-router`: running `/swarm` cleanly under the AgentRouter-Mac `agy` runner (arming a short `schedule`
  timer with `TimerCondition="any"` while waiting for swarm workers).
