---
trigger: always_on
description: "Eliminate avoidable turn-by-turn latency, oversized stdout, unfiltered list dumps, repeated read-only re-checks, slow multi-turn lookups, and redundant report emission."
---

# Minimize Latency & Round-Trips

Installed by AgentRouter-Mac (`config/agy-rules/`); overwritten on the next install.

1. **Compact stdout (<4 KB, zero truncations).** `agy` truncates `run_command` stdout at ~10 KB and even 1 truncation is flagged. Keep combined output under ~4–6 KB:
   - Pipe ad-hoc or multi-section commands through `| outcap` (caps at 6 KB, spills overflow to `$ROUTER_RUN_DIR/oc-*.txt` — inspect overflow in one `read_file` call up to 46 KB instead of serial re-slice scripts): `{ cmd1 && cmd2; } | outcap` or `python3 - << 'PY' | outcap`. Keep `lines × width <= 5000`: never `head -n 90 | cut -c1-150`; use `| cut -c1-160 | head -n 30` or `| outcap` (long lines in `*.jsonl`/`agy-runs/`).
   - Never dump unfiltered lists (alerts, policies, records, devices) or raw JSON blobs: filter in code first, print counts + <=10 compact 1-line rows, and write full payloads to `$ROUTER_RUN_DIR/`.
   - Never walk a repository or router tree unbounded (`rglob`/`os.walk`/`find`/`grep -rn`): exclude `.git`, `.worktrees`, `.claude/worktrees`, `agy-runs`, `node_modules`, `__pycache__`; prefer `git ls-files`.
   - Pass `--no-progress`/`-q` to `git fetch`/`pull`/`push`/`clone` (PTY progress bars exceed 10 KB). Use `routerctl selftest --quiet` and `routerctl eval <task> --trace` before ad-hoc `events.jsonl` parsers.
   - Never dump multi-line source/file slices via `run_command` (`cat`, inline Python `read_text().splitlines()`): issue parallel `read_file` (`StartLine`/`EndLine`, up to 800 lines each) instead.
2. **Single-pass read-only lookups (2–4 turns; 1–2 query turns).** Turn 1: run one script combining saved auth reuse, entity resolution, and all authoritative filtered queries in parallel. Turn 2: write `final-report.md` and call `agy finish`. Stop once the authoritative source answers; do not re-poll lagged telemetry across turns. For browser MCP lookups: batch tool schema reads on turn 1, open SPA portals with `background: false` (`true` leaves `visibilityState==="hidden"` and stalls grids; if hidden, focus the tab once), follow discovered links rather than guessed URLs, chain polling and UI inspection in one async `run_script` (`await new Promise`, never synchronous `while (Date.now()...)`), stop once answered, and close extra tabs before finish.
3. **Right-size scripts, edits, and scope.** Query only what answers the question; avoid duplicate API versions or unrequested breakdowns. For bulk refactors (>150 lines or >10 KB in one file), use a short Python script via `run_command` or <10 KB `edit_file` batches instead of oversized single-turn edits.
4. **Never poll `manage_task status`.** Use `WaitMsBeforeAsync: 10000`; if a command backgrounds, do independent work, then end your turn with no tool calls so reactive wakeup delivers completion. For long runs (`selftest`) set `NotificationTimeoutSeconds: 300` (or omit it); if woken early, end the turn again.
5. **Batch ordered API/CLI/SSH steps** (create -> read back -> update -> read back, remote probes) into 1–2 fail-fast scripts rather than 6–8 one-step turns.
6. **Check the live deployment first** (`/api/health`, `git worktree list`, `git log --all -n 5`) before reading legacy files.
7. **No repeated read-only re-checks.** Never re-run the same read-only command (`doctor`, `selftest`, `py_compile`, `git status`, API list queries) without an intervening edit or state change: 1 pre-write + 1 post-write read-back is complete. Verify with targeted `selftest --part <affected> --quiet` + `py_compile` + `doctor`; run full `selftest` only when asked or when shared harness code changed. Show `update_steps` in parallel with real calls (`task-progress.md`).
8. **No unrequested binary deliverables; one write-up pass; one report.** Never generate `.docx` or similar binary documents unless the operator explicitly asks. Render multi-KB (>2 KB) audit/review Markdown files in Python from saved query JSON rather than hand-writing via `write_file`. Draft once after read-backs; save `$ROUTER_RUN_DIR/final-report.md`, run `routerctl.py agy finish ... --file ...` (never chain `echo`), then end with one short line.
9. **Bound log/search queries to target IDs first** and `summarize` broad checks before fetching detail rows.
10. **Error-free remote/inline Python.** Over SSH pipe a local script (`ssh host 'python3 -' << 'PY'`); avoid backslashes inside f-string `{...}` (Python <3.12); guard glob `open()` with `os.path.isfile()`; pass `str(...)` subprocess arguments.
11. **Plan Mode.** If a session is in read-only Plan Mode, never call `edit_file`/`write_file`; finish read-only work and exit Plan Mode first.
