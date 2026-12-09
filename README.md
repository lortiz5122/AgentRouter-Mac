# AgentRouter-Mac

**macOS task router for Antigravity CLI (`agy`) and Claude Code.**

One router window dispatches tasks to isolated, color-coded worker tabs across all your local projects, monitors every task until it finishes, collects questions and sign-in alerts in one queue, and optionally texts you when you step away. Built specifically for macOS (iTerm2 / Terminal.app, LaunchAgent, macOS notifications, iMessage, and Telegram).

> **Looking for Windows?** See the companion Windows 11 edition: **[AgentRouter-Win](https://github.com/lortiz5122/AgentRouter-Win)** (Windows Terminal, PowerShell, Windows toast notifications, and Telegram).

---

## Table of Contents

1. [What AgentRouter-Mac Does](#what-agentrouter-mac-does)
2. [Architecture](#architecture)
3. [Prerequisites & First-Time Setup (Step-by-Step)](#prerequisites--first-time-setup-step-by-step)
4. [Everyday Usage Walkthrough (With Examples)](#everyday-usage-walkthrough-with-examples)
   - [Sending Your First Task](#1-sending-your-first-task)
   - [Parallel Tasks vs. Follow-Ups](#2-parallel-tasks-vs-follow-ups)
   - [Picking Models on the Fly](#3-picking-models-on-the-fly)
   - [Checking Progress, History & Evaluations](#4-checking-progress-history--evaluations)
   - [Answering Worker Questions & Handling Sign-Ins](#5-answering-worker-questions--handling-sign-ins)
   - [Using the Questions & Results Tabs](#6-using-the-questions--results-tabs)
   - [Managing Worker Windows (`keep`, `release`, `stop`, `close idle`)](#7-managing-worker-windows)
   - [Optional Mobile Texting & Away Mode](#8-optional-mobile-texting--away-mode)
   - [Adjusting Automation Levels](#9-adjusting-automation-levels)
5. [Command Quick Reference](#command-quick-reference)
6. [Configuration Reference (`config/router.json`)](#configuration-reference-configrouterjson)
7. [Security & Privacy Model](#security--privacy-model)
8. [Troubleshooting](#troubleshooting)
9. [Updating & Contributing](#updating--contributing)
10. [License](#license)

---

## What AgentRouter-Mac Does

Running multiple autonomous coding or operations agents across separate folders quickly turns into terminal chaos: lost tabs, focus-stealing popups, unexplained browser sign-in windows, silent stalls, and missed questions when you step away from your Mac.

**AgentRouter-Mac** puts one lightweight coordinator window in charge:
- **Zero-focus-stealing colored worker consoles:** Every worker opens in **one dedicated iTerm2 workers window** (separate from your router window) as a color-coded tab (🟨 yellow, 🟧 orange, 🟩 green, 🩵 blue/cyan, 🌸 pink/magenta) using dedicated iTerm2 Dynamic Profiles. Tabs flash green (`✅`) on completion and red (`❓`) when waiting on you, and close automatically when finished.
- **Parallel isolation with Git worktrees:** Send multiple independent tasks to the same repository at the same time — each gets an isolated `--worktree` so workers never overwrite each other's files.
- **Automatic context compaction:** Every worker tab automatically compacts context via `/compact` at 50% usage (`AGY_CLI_AUTO_COMPACT_OVERRIDE=50%` plus safe turn-boundary fallback) without affecting the router window.
- **Live `Questions` & `Results` tabs:** Your router iTerm2 window opens two live companion tabs — `Questions` (every open decision or sign-in waiting on you) and `Results` (the 10 newest finished tasks and answers with full `detail` expansion).
- **Away-aware notifications & optional texting:** Desktop alerts appear immediately. If you step away from your Mac (`away_idle_seconds`), unanswered questions and completions can be texted via **iMessage** or **Telegram**, and you can reply straight from your phone (`12: B`).
- **Sign-in guard (`PreToolUse` hook + `$BROWSER` gate):** Workers cannot silently pop open browser login windows. Any interactive login or OAuth prompt is paused until the worker alerts you with which task, site, account, and reason it is for.
- **Zero-token post-task evaluation & bounded self-healing:** Every finished `agy` task is evaluated deterministically for errors, hangs, stdout truncation loops, redundant polling, and config drift, with optional bounded self-repair.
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
  │      ├── 🟨 Tab 1: web-app (agy console + git worktree)
  │      ├── 🟧 Tab 2: api-server (agy console)
  │      └── 🟩 Tab 3: docs-site (agy console)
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

## Prerequisites & First-Time Setup (Step-by-Step)

### Step 1: Check macOS & Python requirements

- **macOS 13+** (Ventura, Sonoma, Sequoia, or newer)
- **Python 3.10+** (`python3 --version`) — AgentRouter-Mac uses Python's standard library only (no `pip install` or virtual environment needed).
- **Git** (`git --version`) — required for project discovery and `--worktree` parallel isolation.
- **iTerm2** (recommended) — download from [iterm2.com](https://iterm2.com) or install via `brew install --cask iterm2`. If iTerm2 is not installed, AgentRouter-Mac falls back cleanly to macOS **Terminal.app**.

### Step 2: Install and sign in to your agent CLI first

Before installing AgentRouter-Mac, install and authenticate at least one supported CLI directly in your terminal:

- **Default engine — Antigravity CLI (`agy`):**
  1. Install `agy` and complete its initial login in a regular terminal window.
  2. Confirm it is working before proceeding:
     ```bash
     agy --version
     agy models
     ```
- **Optional legacy engine — Claude Code (`claude`):**
  1. Install Claude Code (`v2.1.236` or newer) and sign in by running `claude` once in a terminal.
  2. Confirm it is working:
     ```bash
     claude --version
     ```
  *(Note: Claude Code and Bun are NOT required if you use the default `agy` engine.)*

### Step 3: Clone the repository and run `install`

AgentRouter-Mac separates its **source repository** from its **live runtime folder** (`<projects_root>/_router`) so your source checkout stays clean and ordinary.

Choose the parent folder that holds your coding projects (for example `~/projects` or `~/dev`), then clone and install:

```bash
mkdir -p ~/projects
cd ~/projects
git clone https://github.com/lortiz5122/AgentRouter-Mac.git
cd AgentRouter-Mac
python3 bin/routerctl.py install ~/projects/_router
```

What `install` sets up automatically:
- Copies runtime scripts, hooks, and output-hygiene shims (`git` no-progress shim + `outcap` stdout byte-capper) into `~/projects/_router`.
- Installs `AGENTS.md` (for `agy`) and `CLAUDE.md` (for legacy Claude Code mode) into `~/projects/_router`.
- Installs standing `agy` rules into `~/.gemini/config/rules/` and skills into `~/.gemini/config/skills/`.
- Registers the global `router-signin-guard` `PreToolUse` hook in `~/.gemini/config/hooks.json`.
- Installs 5 perceptually balanced iTerm2 Dynamic Profiles into `~/Library/Application Support/iTerm2/DynamicProfiles/agent-router-mac-workers.json` (without touching your existing Default profile).
- Creates the `router` command at `~/.local/bin/router` and clears macOS Gatekeeper quarantine from `start-router.command`.

*(If `~/.local/bin` is not already on your `PATH`, add `export PATH="$HOME/.local/bin:$PATH"` to `~/.zshrc` and run `source ~/.zshrc`.)*

### Step 4: Run first-time `setup`

Run the setup wizard once:

```bash
python3 ~/projects/_router/bin/routerctl.py setup
```

Setup asks 5 interactive questions (you can re-run `setup` anytime to change your answers):

| Prompt | What it means | Recommended choice for beginners |
|---|---|---|
| **Projects root folder** | The parent directory containing all your git repos (scanned automatically by `projects` / `rescan`). | `~/projects` (or wherever your repos live) |
| **Automation level** | The safety ceiling for workers: `manual`, `edits`, `auto`, or `full`. | `auto` (safe everyday balance; workers handle reversible edits and ask on risky actions) |
| **Text channel** | Optional phone notifications when you step away: `imessage`, `telegram`, or `none`. | `none` to start locally, or `imessage` / `telegram` if you want mobile alerts |
| **Start the router at login** | Installs a macOS LaunchAgent (`~/Library/LaunchAgents/com.agent-router.start.plist`) so the router opens automatically on login. | `y` (toggle anytime with `login-item on\|off`) |
| **Router & worker terminal apps** | Which terminal app hosts the router window and the dedicated workers window. | `iTerm` for both (falls back to `Terminal` automatically if iTerm2 isn't installed) |

### Step 5: Start the router and run a health check

Start the router from any terminal window:

```bash
router
```

*(Or double-click / run `~/projects/_router/start-router.command`.)*

What happens when you start it:
1. It runs `doctor` automatically and flags any missing setup step with the exact fix.
2. It launches the background daemon (if not already running).
3. It opens your **Router** window along with live **`Questions`** and **`Results`** companion tabs in iTerm2.

You can also run diagnostics and the isolated self-test suite anytime from a terminal:

```bash
~/projects/_router/bin/routerctl doctor
~/projects/_router/bin/routerctl selftest
```

- `doctor` checks binaries, Python, permissions, daemon health, terminal config, rules budget, and texting setup.
- `selftest` runs the full parallel test suite inside a temporary directory without touching your live state.

---

## Everyday Usage Walkthrough (With Examples)

Once the router window is open, you interact with it in **plain English** or with **bare command words** (no leading slash `/`).

### 1. Sending Your First Task

Just describe what you want done in plain English — you do not need to `cd` into a project or pick a model:

```text
In web-app, add a dark mode toggle to the settings page and write unit tests for it.
```

What happens next:
1. The router matches `web-app` from your scanned projects folder (if two projects could match, or none match, it asks one clarifying question).
2. It chooses the best model based on task kind and track record, then replies in one line:
   ```text
   ## ⚪ STATUS
   Sent 🟨 task 1 (add dark mode toggle) to agy on gemini-4-neon-high (default for build tasks) in web-app; console open in the background.
   ```
3. In the background (without stealing your keyboard focus), a dedicated **Workers** iTerm2 window opens with a **🟨 yellow tab** titled `🟨 #1 · add dark mode toggle`.
4. You can glance at that tab anytime to see live progress (`update_steps` checklist + tool output), or keep working in other apps.
5. When the task finishes:
   - The worker tab flashes **emerald green (`✅`)**.
   - The router immediately prints a clean plain-English summary under `## ✅ DONE` (what you asked, one-line verdict, 3–5 flat bullets covering changes and verification, and commit/run-folder status).
   - The summary is added to the **`Results`** tab, and the worker tab closes cleanly after a brief grace period.

### 2. Parallel Tasks vs. Follow-Ups

- **Running independent tasks in parallel:** Send two or more unrelated requests (in one message or back-to-back) and the router runs them **simultaneously** in separate colored tabs:
  ```text
  1) Audit API rate limits in api-server.
  2) Add a CSV export button to web-app.
  3) Fix the flaky pagination test in web-app.
  ```
  Notice tasks 2 and 3 both target `web-app`: AgentRouter-Mac automatically starts task 3 in an isolated **Git worktree** (`--worktree`, e.g., `web-app/.worktrees/agy-task-3`) on its own branch so the two workers never collide.

- **Sending a follow-up to a running task:** If a worker is already working on task 2 and you want to add or tweak something in that same task, just type:
  ```text
  tell 2 also include a timestamp column in the CSV export
  ```
  The router injects your follow-up directly into task 2's live conversation (`./bin/routerctl agy add 2`) without opening a second tab. If task 2 already finished, the router automatically continues its conversation (`--continues 2`).

### 3. Picking Models on the Fly

By default, the router chooses the model automatically (`lookup` tasks run on faster `gemini-4-neon-medium`; complex `fix`/`build`/`research` tasks default to `gemini-4-neon-high`). To override the model for any single task, add `@<model>` anywhere in your request:

| Tag | Maps to | Best for |
|---|---|---|
| `@low` | `gemini-4-neon-low` | Fast, trivial read-only checks |
| `@medium` | `gemini-4-neon-medium` | Standard lookups and quick edits |
| `@high` | `gemini-4-neon-high` | Everyday features, bug fixes, multi-file work |
| `@xhigh` | `gemini-4-neon-xhigh` | Hard debugging, architecture, deep audits |
| `@opus` | `claude-opus-5-5-high` | Explicit Claude Opus run |
| `@sonnet` | `claude-sonnet-5-5-high` | Explicit Claude Sonnet run |

Examples:
```text
check which branches are stale in api-server @low
design a zero-downtime schema migration for billing @xhigh
review the pull request diff in web-app @opus
```

*(You can also pass any exact model ID printed by `agy models`.)*

### 4. Checking Progress, History & Evaluations

Type any of these bare commands in the router window:

```text
status        # Live table of active tasks, colors, models, and elapsed time (+ Texts: on/off)
queue         # Every open question, block, or sign-in waiting on your reply
projects      # All discovered repositories under your projects root
results       # The 10 newest finished tasks and direct answers (mirrors the Results tab)
detail r1     # Print the full, untruncated report for Results entry #1
detail task4  # Print the full report for task 4
track         # Per-kind, per-model success rates and first-time completion statistics
learnings     # Recent deterministic post-task evaluations and self-heal history
eval 4        # Detailed performance/error breakdown for task 4 (turns, tokens, findings)
```

### 5. Answering Worker Questions & Handling Sign-Ins

- **When a worker needs your decision (`NEEDS_INPUT`):**
  - Its worker tab flashes **red (`❓`)**, a macOS desktop alert appears, the question shows up in your **`Questions`** tab, and the router prints:
    ```text
    ## 🔴 QUESTION FOR YOU
    #12 🟧 api-server · Task 4: upgrade caching layer

    Redis 7 requires updating the Docker Compose volume layout. How should I proceed?
    - A) Migrate the compose file and keep a backup of the old volume (default)
    - B) Pin Redis 6 for now and leave volumes unchanged
    Next: I will apply your choice and run the integration suite.

    🟢🟢 Your answer? Type 12: <answer> (default A) 🟢🟢
    ```
  - Reply right in the router window (or by text if you're away):
    ```text
    12: A
    ```
    *(Or `12 A`, or a custom instruction like `12: go with A and update the README too`.)*
  - Your answer is injected immediately into the live worker, item `#12` disappears from the `Questions` tab within 2 seconds, and the worker continues to completion.

- **When a worker needs an interactive sign-in (`LOGIN`):**
  - Workers are blocked by `bin/signin_hook.py` and `bin/signin_browser.py` from silently popping up login windows.
  - Instead, the worker runs `routerctl signin`, which fires a desktop notification, opens a clear local interstitial page in the background explaining **which task, site, account, and reason** the login is for, and prints `## 🟠 ACTION FOR YOU` in the router window.
  - Complete the sign-in in your browser, then tell the router:
    ```text
    15: done
    ```
  - The waiting worker resumes right where it left off.

### 6. Using the `Questions` & `Results` Tabs

When the router starts in iTerm2, it automatically opens two companion tabs in the router window:
- **`Questions` tab:** Always shows every open question waiting on you — wrapped cleanly to the tab width, with the open count in the tab title. Entries vanish automatically as soon as you answer or the task resolves them.
- **`Results` tab:** Always keeps the 10 newest finished tasks and direct answers, numbered `r1`–`r10` with each worker's color marker, task number, timestamp, and a 1–2 sentence summary. Type `detail r3` or `detail task14` in the router tab whenever you want the complete report.

*(If you ever close either tab accidentally, re-open them from the router folder with `./bin/routerctl questions --tab` or `./bin/routerctl results --tab`.)*

### 7. Managing Worker Windows

Finished worker tabs stay open briefly so you can read the output or type a follow-up directly in the tab, then close automatically. You have full manual control anytime:

```text
keep 4        # Keep task 4's tab open indefinitely (never auto-closes on DONE or close idle)
release 4     # Re-enable automatic closing for task 4's tab
stop 4        # Stop task 4 and close its tab immediately
close idle    # Close all finished, non-kept idle worker tabs at once
```

### 8. Optional Mobile Texting & Away Mode

If you want the router to reach you on your phone while you're away from your Mac (and let you send tasks or answers by text):

- **iMessage setup (macOS native — no plugins needed):**
  1. Run `setup` and choose text channel `imessage`.
  2. In **System Settings → Privacy & Security → Full Disk Access**, enable your router terminal app (**iTerm** or **Terminal**) so the daemon can read inbound replies from `~/Library/Messages/chat.db`.
  3. Start the router and send one text message to yourself in Messages (or run `./bin/routerctl set-chat <chat_id>`) so the router learns your chat ID.

- **Telegram setup (native Python Bot API — no plugins or Bun needed):**
  1. Message `@BotFather` in Telegram, run `/newbot`, and copy your bot token.
  2. Run `setup`, choose `telegram`, and paste the token when prompted (saved with `0600` permissions at `~/.claude/channels/telegram/.env`).
  3. Send one message to your new bot while the router is running so it pairs your chat ID automatically.

- **Controlling texts & away status in the router window:**
  ```text
  texts         # Show whether outbound texting is ON or OFF
  texts off     # Mute ALL outbound texts (desktop alerts & tabs still work; inbound texts still arrive)
  texts on      # Re-enable outbound texts
  away          # Force away mode ON (text alerts right away even if you're at your Mac)
  here          # Force present mode (never text while forced here)
  auto          # Return to automatic macOS idle detection (default: away after 5 minutes idle)
  ```
  While away, reply to any texted question with its item number and answer (e.g., `12 B`), or text a brand-new task directly to the router.

### 9. Adjusting Automation Levels

The automation switch sets the maximum autonomy ceiling for newly dispatched workers:

| Level | Permission mode | What workers do |
|---|---|---|
| `manual` | `default` | Send a plan as `NEEDS_INPUT` first, then ask before every choice |
| `edits` | `acceptEdits` | Edit files freely inside the project; escalate material design choices |
| `auto` | `auto` | Decide reversible choices automatically; escalate risky or external actions |
| `full` | `bypassPermissions` | Escalate only irreversible actions, external changes, and sign-ins |

Commands in the router window:
```text
automation                 # Show the current ceiling
automation edits           # Lower/raise ceiling for new worker windows
deploy staging @manual     # Lower the level for one specific task (tasks can only lower, never raise)
```
*(For safety, `full` can only be enabled from a real local terminal via `./bin/routerctl automation full` or during `setup` — never over text.)*

---

## Command Quick Reference

| Command | Action |
|---|---|
| `<plain-English request>` | Match project, pick model, dispatch background worker tab |
| `<request> @<model\|level>` | Override model (`@low`, `@medium`, `@high`, `@xhigh`, `@opus`, `@sonnet`) or lower automation (`@manual`, `@edits`) |
| `<id>: <answer>` or `<id> <answer>` | Answer an open question (`NEEDS_INPUT`), block, or sign-in (`LOGIN`) |
| `tell <task> <text>` | Send follow-up instructions into a running task's live conversation |
| `status` / `queue` / `projects` | Inspect active tasks, open items, or discovered repositories |
| `rescan` | Rescan your projects root folder after adding/removing repos |
| `results` / `detail r<n>` / `detail task<n>` | View the 10 newest results or expand a full report |
| `keep <task>` / `release <task>` | Pin a worker tab open or re-enable auto-close |
| `stop <task>` / `close idle` | Stop a task or close finished idle worker tabs |
| `away` / `here` / `auto` | Override or restore automatic macOS away detection |
| `texts` / `texts on` / `texts off` | Check or toggle outbound mobile texting |
| `automation [level]` | View or change the global automation ceiling |
| `track` / `learnings` / `eval <task>` | View model track record, self-evaluations, or per-task diagnostics |
| `doctor` / `selftest` | Run environment checks or the isolated self-test suite |

---

## Configuration Reference (`config/router.json`)

Created by `setup`; edit directly and the daemon picks up changes automatically:

| Key | Default | Meaning |
|---|---|---|
| `engine` | `agy` | CLI engine: `agy` (Antigravity CLI) or `claude` (legacy Claude Code) |
| `projects_root` | `~/projects` | Parent directory scanned for git repositories |
| `automation` | `auto` | Global automation ceiling (`manual`, `edits`, `auto`, `full`) |
| `max_workers` | `6` | Maximum concurrent worker tabs |
| `router_terminal` | `iTerm` | Terminal app for the router window (`iTerm` or `Terminal`) |
| `worker_terminal` | `iTerm` | Terminal app for the dedicated workers window (`iTerm` or `Terminal`) |
| `router_model` | `gemini-4-neon-high` | Model used by the router session |
| `worker_model` | `""` | Fallback worker model when none is specified |
| `text_channel` | `imessage` | Text channel: `imessage`, `telegram`, or `none` |
| `texts` | `true` | Master outbound texting toggle (`routerctl texts --set on\|off`) |
| `away_idle_seconds` | `300` | Seconds of macOS input idle before you count as away |
| `ack_seconds` | `600` | Wait before escalating an unanswered item by text while away |
| `backstop_seconds` | `120` | Extra wait before the daemon sends a fixed backstop text if the router is silent |
| `backstop_gap_seconds` | `600` | Minimum interval between coalesced backstop texts |
| `start_at_login` | `true` | LaunchAgent auto-start on macOS login (`routerctl login-item on\|off`) |
| `self_heal` | `true` | Enable deterministic post-task evaluation and bounded Tier 1/Tier 2 self-healing |
| `self_heal_repo` | `AgentRouter-Mac` | Repository name targeted by bounded Tier 2 self-heal tasks |
| `self_heal_cooldown_seconds` | `3600` | Per-issue cooldown between Tier 2 self-heal dispatches |
| `self_heal_max_concurrent` | `1` | Maximum simultaneous Tier 2 self-heal tasks |
| `self_heal_recurrence_threshold` | `3` | Occurrences needed before a low-severity efficiency issue triggers Tier 2 repair |
| `browser_rules` | `[]` | Optional list of `{"match": "<regex>", "browser": "Firefox\|Chrome"}` rules for `signin` |
| `project_overrides` | `{}` | Per-project `aliases`, `description`, `text_detail: "none"`, and `auto_default_minutes` |

**Example `project_overrides` & `browser_rules` snippet:**
```json
{
  "browser_rules": [
    { "match": "portal\\.azure\\.com|admin@", "browser": "Firefox" },
    { "match": "personal@", "browser": "Chrome" }
  ],
  "project_overrides": {
    "client-finance-app": {
      "aliases": ["finance", "billing"],
      "text_detail": "none"
    },
    "video-app": {
      "auto_default_minutes": 20
    }
  }
}
```

---

## Security & Privacy Model

- **Local-only state and IPC:** All state stays on your Mac. The fast read-only daemon IPC server binds exclusively to `127.0.0.1` on an ephemeral port, uses a random 128-bit token verified with constant-time `hmac.compare_digest`, writes `state/daemon-ipc.json` atomically with mode `0600`, and serves only an explicit read-only command allowlist.
- **Sign-in Guard:** `bin/signin_hook.py` (`PreToolUse`) and `bin/signin_browser.py` (`$BROWSER`) prevent workers from silently opening browser logins or interactive CLI auth flows (`az login`, `gh auth login`, `gcloud auth login`, `aws sso login`, `wrangler login`, MSAL interactive calls, OAuth URLs) until the worker notifies you via `routerctl signin`. Sign-in HTML interstitials enforce `http`/`https` schemes to prevent `javascript:` XSS.
- **Credential & secret hygiene:** Router rules forbid accepting, storing, or relaying passwords, API tokens, or MFA codes through chat or texts. Telegram bot tokens are saved atomically with mode `0600`.
- **Per-project text privacy:** Setting `"text_detail": "none"` for a project ensures outbound texts carry only the item ID, worker name, and kind — never task details or file contents.
- **Sensitive-task flag (`--sensitive`):** Pass `--sensitive` to `track pick`, `spawn`, or `task` to keep sensitive tasks on your primary configured model without automatic share routing.
- **Two-Way vs. One-Way Door guardrails:** Shipped `pr-merge-policy.md` requires workers to stop and ask for explicit `"yes"` confirmation (`NEEDS_INPUT`) before destructive, irreversible, security-sensitive, or public-publishing actions.

---

## Troubleshooting

Run `doctor` first — it checks every dependency and prints the exact fix for any `FAIL` or `WARN`:

```bash
~/projects/_router/bin/routerctl doctor
```

| Symptom | Fix |
|---|---|
| `command not found: router` | Add `export PATH="$HOME/.local/bin:$PATH"` to `~/.zshrc`, restart your terminal, or run `~/projects/_router/start-router.command` directly. |
| New project folder doesn't show up | Type `rescan` in the router window (or run `./bin/routerctl scan`). |
| macOS Gatekeeper blocks `start-router.command` | Re-run `python3 ~/projects/_router/bin/routerctl.py setup` or run `xattr -d com.apple.quarantine ~/projects/_router/start-router.command`. |
| iMessage replies aren't arriving | Grant **Full Disk Access** to **iTerm** (or **Terminal**) in *System Settings → Privacy & Security → Full Disk Access*, restart the terminal app, and text yourself once so `state/operator_chat` is saved. |
| Worker tabs open without colors in iTerm2 | Confirm iTerm2 is installed and restart iTerm2 once after `setup` so it loads `~/Library/Application Support/iTerm2/DynamicProfiles/agent-router-mac-workers.json`. |
| `agy` or `claude` fails to start a task | Run `agy --version` (or `claude --version`) in a plain terminal and verify you are signed in before starting the router. |
| Legacy Claude Code worker shows `STARTUP_BLOCKED` / `UNTRUSTED` | Open that project folder once with `claude` in a regular terminal and accept the folder trust prompt. |
| Something broke after editing router source | Run `python3 bin/routerctl.py selftest` in the source folder, then re-run `python3 bin/routerctl.py install ~/projects/_router`. |

---

## Updating & Contributing

### Updating after local edits

Whenever you pull updates or edit source files in `AgentRouter-Mac`, re-run `install` to deploy them to your live `_router` folder:

```bash
cd ~/projects/AgentRouter-Mac
git pull
python3 bin/routerctl.py install ~/projects/_router
```

The background daemon reloads automatically. Restart the router session if `AGENTS.md` or `ROUTER.md` changed.

### Contributing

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
