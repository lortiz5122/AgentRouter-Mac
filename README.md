# AgentRouter-Mac

**macOS task router for Antigravity CLI (`agy`) and Claude Code.**

One router window dispatches tasks to isolated, color-coded worker tabs across all your local projects, monitors every task until it finishes, collects questions and sign-in alerts in one queue, and texts you if you step away. Built specifically for macOS (iTerm2 / Terminal.app, LaunchAgent, macOS notifications, iMessage, and Telegram).

> **Paired with Windows?** Looking for the Windows 11 edition (Windows Terminal, PowerShell, toast notifications, Telegram)? See **AgentRouter-Win**.

---

## Why AgentRouter-Mac?

Running multiple autonomous coding or operations agents across separate repos quickly turns into tab chaos: forgotten windows, silent stalls, unexplained browser login prompts, and missed questions when you step away from your desk.

**AgentRouter-Mac** puts one lightweight coordinator session in charge:
- **Zero-focus-stealing colored worker consoles:** Every worker opens in one dedicated iTerm2 workers window (separate from your router window) as a color-coded tab (🟨 yellow, 🟧 orange, 🟩 green, 🩵 blue/cyan, 🌸 pink/magenta) using dedicated iTerm2 Dynamic Profiles. Tabs flash green (`✅`) on completion and red (`❓`) when waiting on you, and close cleanly when finished.
- **Parallel isolation with Git worktrees:** Dispatch multiple independent tasks to the same repository simultaneously with `--worktree`, or feed follow-ups into a running worker with `agy add`.
- **Automatic context compaction:** Every worker tab automatically compacts context at 50% usage (`AGY_CLI_AUTO_COMPACT_OVERRIDE=50%` plus safe turn-boundary fallback) without affecting the router window.
- **Live Questions & Results tabs:** Your router window runs alongside two live status tabs — `Questions` (every open decision or sign-in waiting on you) and `Results` (the 10 newest finished tasks and answers with full `detail` expansion).
- **Away-aware notifications & texting:** Desktop notifications fire immediately; if you are idle/away (`away_idle_seconds`), unanswered questions and completions are texted via **iMessage** or **Telegram**, and you can reply directly from your phone (`12: B`).
- **Sign-in guard (`PreToolUse` hook + `$BROWSER` gate):** Workers cannot silently pop open browser sign-in windows. Any interactive login or OAuth prompt is blocked until the worker alerts you with which task, service, account, and reason it is for.
- **Zero-token post-task evaluation & bounded self-healing:** Every finished `agy` task is deterministically evaluated for errors, hangs, stdout truncation loops, redundant polling, and config drift, with optional bounded self-repair.
- **Two engines:** Defaults to **Antigravity CLI (`agy`)** with zero Claude Code or Bun dependency; also supports **Claude Code** (`"engine": "claude"`).

---

## Architecture

```text
You (Terminal / iTerm2, or iMessage / Telegram when away)
  │
  ▼
Router Window (iTerm2 / Terminal.app — 3 tabs: Router, Questions, Results)
  │  agy + AGENTS.md + .agents/hooks.json   (or legacy Claude Code + CLAUDE.md)
  │  ./bin/routerctl agy task | agy add | close --answer | watch --exit-on-event
  │
  ├──▶ Dedicated iTerm2 Workers Window (background, never steals focus)
  │      ├── 🟨 Tab 1: project-a (agy console + git worktree)
  │      ├── 🟧 Tab 2: project-b (agy console)
  │      └── 🟩 Tab 3: project-c (agy console)
  │
  ▼
Background Daemon + Sign-in Guard (signin_hook.py + signin_browser.py)
  ├── Localhost read-only IPC listener (state/daemon-ipc.json, mode 0600)
  ├── Active health & silent-stall monitoring (events.jsonl + background logs)
  ├── macOS desktop notifications + iTerm2 tab flashing
  └── Optional iMessage (Messages chat.db) / Telegram Bot API poller & backstop
```

All durable state lives on disk under `<install>/state/` and `<install>/agy-runs/`, so restarting or compacting the router session never loses open tasks, queue items, or history.

---

## Prerequisites

1. **macOS** (macOS 13+ recommended) with **Python 3.10+** (`python3` — stdlib only, zero pip dependencies).
2. **An AI agent CLI already installed and authenticated in your terminal:**
   - **Default engine (`agy`):** Install **Antigravity CLI (`agy`)** and complete initial sign-in/configuration in a terminal first (`agy --version` and `agy models` should work).
   - **Optional legacy engine (`claude`):** Install **Claude Code** (`v2.1.236+`) and sign in via `claude` first (requires Bun only if using Claude Code channel plugins).
3. **Terminal app:** **iTerm2** is strongly recommended (enables dedicated multi-tab colored workers window, Dynamic Profiles, tab flashing, and `Questions`/`Results` tabs). Falls back cleanly to **Terminal.app** if iTerm2 is not installed.
4. **Optional texting:**
   - **iMessage:** Signed in to Messages on macOS with Full Disk Access granted to your router terminal app (for reading inbound replies from `~/Library/Messages/chat.db`).
   - **Telegram:** A bot token from `@BotFather` (handled natively in Python via the Telegram Bot API — no plugins or Bun needed).

---

## Quickstart

This repository is the source tree. AgentRouter-Mac runs from an installed runtime copy inside your projects root (for example `~/projects/_router`), keeping the source repository clean.

### 1. Clone and install

```bash
git clone https://github.com/<owner>/AgentRouter-Mac.git
cd AgentRouter-Mac
python3 bin/routerctl.py install ~/projects/_router
```

What `install` does:
- Copies runtime scripts, hooks, shims (`git` no-progress shim, `outcap` stdout byte-capper), and rules into `~/projects/_router`.
- Installs `AGENTS.md` (for `agy`) and `CLAUDE.md` (for legacy Claude Code mode).
- Installs standing `agy` rules into `~/.gemini/config/rules/` and skills into `~/.gemini/config/skills/`.
- Installs the global `router-signin-guard` `PreToolUse` hook into `~/.gemini/config/hooks.json`.
- Creates color-calibrated iTerm2 Dynamic Profiles (`~/Library/Application Support/iTerm2/DynamicProfiles/agent-router-mac-workers.json`) without modifying your Default profile.
- Creates a `router` launcher command in `~/.local/bin/router` and removes macOS Gatekeeper quarantine from `start-router.command`.

### 2. First-run setup

```bash
~/projects/_router/start-router.command
```

Or run setup directly:

```bash
python3 ~/projects/_router/bin/routerctl.py setup
```

Setup prompts for:
- **Projects root folder** (the parent folder containing your git repositories)
- **Automation level** (`manual`, `edits`, `auto`, or `full`)
- **Text channel** (`imessage`, `telegram`, or `none`)
- **Start at login** (`y` / `n`, installs a macOS LaunchAgent)
- **Router & worker terminal apps** (defaults to `iTerm` when installed, else `Terminal`)

After setup, type `router` in any terminal to launch the router or bring it forward.

### 3. Verify your installation

```bash
~/projects/_router/bin/routerctl doctor
~/projects/_router/bin/routerctl selftest
```

- `doctor` checks CLI binaries, Python, permissions, daemon health, terminal setup, rules budget, and texting config, printing actionable fixes for any `FAIL` or `WARN`.
- `selftest` runs the full parallel test suite in an isolated temporary directory without touching your live state.

---

## Everyday Commands

In the router window (or via text when away), type bare commands without a leading slash:

| Command | What it does |
|---|---|
| `<any task request>` | Matches the project, chooses a model from track record & kind, and dispatches an `agy` worker tab |
| `<task> @<model>` | Overrides model for one task (`low`, `medium`, `high`, `xhigh`, `neon`, `opus`, `sonnet`, or exact `agy models` ID) |
| `<id>: <answer>` or `<id> <answer>` | Answers an open question (`NEEDS_INPUT`), block, or sign-in (`LOGIN`) item and injects it into the live worker |
| `status` | Shows live tasks, active workers, model/effort, console status, and `Texts: on/off` |
| `queue` | Lists every open question, sign-in, or action waiting on you |
| `projects` / `rescan` | Lists discovered projects under your projects root or rescans folders |
| `results` | Shows the 10 newest finished tasks and direct answers (mirrors the `Results` tab) |
| `detail r<n>` / `detail task<n>` | Prints the full report or answer for a Results entry or task number |
| `tell <task> <text>` | Sends a follow-up instruction into a running task's live conversation |
| `keep <task>` / `release <task>` | Prevents a worker tab from auto-closing on completion, or re-enables auto-close |
| `stop <task>` / `close idle` | Stops a task tab or closes idle finished worker tabs |
| `away` / `here` / `auto` | Overrides away detection (controls when unanswered items are texted) |
| `texts` / `texts on` / `texts off` | Master switch for all outbound texts (desktop alerts and tabs stay active) |
| `automation [level]` | Views or changes the automation ceiling (`manual`, `edits`, `auto`, `full`) |
| `track` | Shows per-kind, per-model task success rates and first-time completion stats |
| `learnings` / `eval <task>` | Inspects deterministic post-task evaluations, recurring issues, and self-heal history |
| `doctor` / `selftest` | Runs environment diagnostics or the isolated self-test suite |

---

## Automation Levels

| Level | Permission mode | When the worker asks you |
|---|---|---|
| `manual` | `default` | Sends a plan first, then asks before every decision |
| `edits` | `acceptEdits` | Edits freely inside the project; escalates material choices |
| `auto` | `auto` | Decides reversible choices; escalates risky or external actions |
| `full` | `bypassPermissions` | Escalates only irreversible actions, external changes, and sign-ins |

The switch is a ceiling: individual tasks can lower it (`fix login bug @manual`), never raise it. Setting `full` requires an interactive terminal (cannot be enabled over text).

---

## Configuration (`config/router.json`)

Created by `setup`; edit directly and the daemon picks up changes automatically:

| Key | Default | Meaning |
|---|---|---|
| `engine` | `agy` | CLI engine: `agy` (Antigravity CLI) or `claude` (legacy Claude Code) |
| `projects_root` | `~/projects` | Parent directory scanned for git projects |
| `automation` | `auto` | Global automation ceiling (`manual`, `edits`, `auto`, `full`) |
| `max_workers` | `6` | Maximum concurrent worker tabs |
| `router_terminal` | `iTerm` | Terminal app for the router window (`iTerm` or `Terminal`) |
| `worker_terminal` | `iTerm` | Terminal app for the dedicated workers window (`iTerm` or `Terminal`) |
| `router_model` | `gemini-4-neon-high` | Model used by the router session |
| `worker_model` | `""` | Fallback worker model when none is specified |
| `text_channel` | `imessage` | Outbound/inbound text channel: `imessage`, `telegram`, or `none` |
| `texts` | `true` | Master outbound texting toggle (`routerctl texts --set on\|off`) |
| `away_idle_seconds` | `300` | Seconds of macOS input idle before you count as away |
| `ack_seconds` | `600` | Wait before escalating an unanswered item by text while away |
| `backstop_seconds` | `120` | Extra wait before the daemon sends a fixed backstop text if the router is silent |
| `backstop_gap_seconds` | `600` | Minimum interval between backstop texts (coalesced summary) |
| `start_at_login` | `true` | LaunchAgent auto-start on macOS login (`routerctl login-item on\|off`) |
| `self_heal` | `true` | Enable deterministic post-task evaluation and bounded Tier 1/Tier 2 self-healing |
| `self_heal_repo` | `AgentRouter-Mac` | Repository name targeted by bounded Tier 2 self-heal tasks |
| `self_heal_cooldown_seconds` | `3600` | Per-issue cooldown between Tier 2 self-heal dispatches |
| `self_heal_max_concurrent` | `1` | Maximum simultaneous Tier 2 self-heal tasks |
| `self_heal_recurrence_threshold` | `3` | Occurrences needed before a low-severity efficiency issue triggers Tier 2 repair |
| `browser_rules` | `[]` | Optional list of `{"match": "<regex>", "browser": "Firefox\|Chrome"}` rules for `signin` |
| `project_overrides` | `{}` | Per-project `aliases`, `description`, `text_detail: "none"`, `auto_default_minutes` |

---

## Worker Consoles, Questions & Results

- **Dedicated Workers Window:** All worker consoles open in one iTerm2 window tracked in `state/worker-iterm-window.json` using 5 perceptually balanced pastel Dynamic Profiles (yellow, orange, green, cyan, pink/magenta). Compact titles (`🟩 #42 · add dark mode`) stay readable with zero truncation.
- **Questions Tab:** Opens beside your router tab and lists every open `NEEDS_INPUT` item with options and recommended defaults. Entries clear automatically within 2 seconds of answering.
- **Results Tab:** Tracks the 10 newest finished tasks and direct answers with color markers, task numbers, and brief summaries. Run `detail r3` or `detail task42` for the full report.
- **Live Task Progress (`update_steps`):** Shipped `agy` rules instruct every worker to show a live checklist in its console without adding extra turns.
- **Output Hygiene Shims:** Worker `PATH` includes `bin/agy_shims/git` (injects `--no-progress` on fetch/pull/push/clone to prevent PTY progress-bar truncation) and `bin/agy_shims/outcap` (caps stdout at 6 KB and spills overflow to mode-`0600` `$ROUTER_RUN_DIR/oc-*.txt` for clean `read_file` inspection).
- **Post-Task Self-Evaluation:** Writes `eval.json` in each run folder and logs trends to `state/learnings.jsonl`. Tier 1 automatically repairs safe config drift; Tier 2 dispatches a bounded `--worktree --no-self-heal` fix task only against the router source repository itself (never external repos or production systems).

---

## Security & Privacy Model

- **Local-only state and IPC:** All state stays on your Mac. The fast read-only daemon IPC server binds exclusively to `127.0.0.1` on an ephemeral port, uses a random 128-bit token verified with constant-time `hmac.compare_digest`, writes `state/daemon-ipc.json` atomically with mode `0600`, and only serves an explicit allowlist of read-only commands.
- **Sign-in Guard:** `bin/signin_hook.py` (`PreToolUse`) and `bin/signin_browser.py` (`$BROWSER`) prevent workers from silently launching browser logins or interactive CLI auth flows (`az login`, `gh auth login`, `gcloud auth login`, `aws sso login`, `wrangler login`, MSAL interactive calls, OAuth URLs) until the worker notifies you via `routerctl signin`. Sign-in HTML interstitials validate `http`/`https` schemes before rendering links.
- **Credential & secret hygiene:** Router rules forbid accepting, storing, or relaying passwords, API tokens, or MFA codes through chat or texts. Telegram bot tokens are stored with mode `0600`.
- **Per-project text privacy:** Set `"project_overrides": {"my-private-repo": {"text_detail": "none"}}` so outbound texts for that project contain only the item ID, worker name, and kind — never task details or file contents.
- **Sensitive-task flag (`--sensitive`):** Pass `--sensitive` to `track pick`, `spawn`, or `task` to keep sensitive tasks on your primary configured model without automatic engine/share routing.
- **Two-Way vs. One-Way Door guardrails:** Shipped `pr-merge-policy.md` requires workers to halt and request explicit confirmation (`NEEDS_INPUT`) before destructive, irreversible, security-sensitive, or public-publishing actions.

---

## Updating After Local Changes

When you edit source files in `AgentRouter-Mac`, re-run `install` to deploy updates to your live `_router` folder:

```bash
python3 bin/routerctl.py install ~/projects/_router
```

The background daemon detects updated files and reloads automatically. Restart the router session if `AGENTS.md` or `ROUTER.md` changed.

---

## Contributing

1. Fork the repository and create a feature branch.
2. Make focused changes and add regression coverage in `bin/routerctl_selftest.py`.
3. Verify locally on macOS:
   ```bash
   python3 -m py_compile bin/*.py bin/agy_shims/outcap.py
   python3 bin/routerctl.py selftest
   ```
4. Open a pull request describing the change and verification results.

---

## License

MIT License — see [LICENSE](LICENSE).
