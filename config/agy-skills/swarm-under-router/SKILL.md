---
name: swarm-under-router
description: "Run /swarm cleanly under the AgentRouter-Mac agy runner: arm a short schedule timer with TimerCondition any while waiting for swarm workers so the runner does not restart the session, and know when a single worker is faster."
---

Installed by AgentRouter-Mac (`config/agy-skills/`) into `~/.gemini/config/skills/`; overwritten on the next install.

# Running `/swarm` cleanly under the AgentRouter-Mac `agy` runner

- **Why `/swarm` coordinators get interrupted under `routerctl.py`:** `routerctl.py` tracks background shell commands and `schedule` timers via `AGY_BG_RE` (`running as a background task with task id: ...`), but does not track native `/swarm` workers directly. If a `/swarm` coordinator ends its turn to wait for workers without an active `schedule` timer or background task, `routerctl.py` treats the turn as an early exit after 3 seconds and sends a nudge that can disrupt active swarm workers mid-flight.
- **How to wait safely for `/swarm` workers under the router:** Before ending a coordinator turn to wait for worker board posts, arm a short `schedule(DurationSeconds=30, Prompt="Check swarm board", TimerCondition="any")` in the same turn as `swarm(add)` / `post_message`. That registers a task ID with `routerctl.py` so it does not restart the session, while `TimerCondition="any"` wakes the coordinator immediately as soon as any worker posts.
- **Speed guidance:** Spawning LLM swarm workers adds ~25–45s of per-worker startup/turn overhead. For fast API-bound workflows (such as small status or log checks), a single worker running parallel Python `ThreadPoolExecutor` queries finishes in a few seconds, significantly faster than `/swarm`. Reserve `/swarm` for large multi-turn parallel workstreams where independent agent reasoning and editing outweigh worker spawn latency.
